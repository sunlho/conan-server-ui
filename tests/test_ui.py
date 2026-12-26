import base64
import os
import pytest
from webtest import TestApp

from conan.api.model import PkgReference, RecipeReference
from conan.internal.model.manifest import FileTreeManifest
from conan.internal.paths import CONANINFO, CONAN_MANIFEST
from conan.internal.util.files import save, save_files
from conan.test.assets.genconanfile import GenConanfile
from conan.test.utils.test_files import temp_folder
from conans.server.crypto.jwt.jwt_credentials_manager import JWTCredentialsManager
from conans.server.rest.server import ConanServer
from conans.server.service.authorize import BasicAuthenticator, BasicAuthorizer
from conans.server.store.disk_adapter import ServerDiskAdapter
from conans.server.store.server_store import ServerStore

from conan_server_ui import attach_ui


def _basic_header(user, password):
    token = base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
    return {"Authorization": f"Basic {token}"}


def _build_server(store_dir, read_perms, users=None):
    users = users or {"alice": "secret", "bob": "bobpass"}
    authorizer = BasicAuthorizer(read_perms, [("*/*@*/*", "*")])
    authenticator = BasicAuthenticator(users)
    creds = JWTCredentialsManager("test_secret_key", 120)
    adapter = ServerDiskAdapter("http://localhost:9300/v2", store_dir)
    store = ServerStore(storage_adapter=adapter)
    server = ConanServer(9300, creds, authorizer, authenticator, store, ["revisions"])
    attach_ui(server)
    return server, store


def _populate_sample_store(store):
    # Conan 2 style recipe (no user/channel) with two revisions and two package revisions
    zlib_r1 = RecipeReference("zlib", "1.3.1", None, None, "aaaa1111000000000000000000000001")
    zlib_r2 = RecipeReference("zlib", "1.3.1", None, None, "bbbb2222000000000000000000000002")

    for ref, content in (
        (zlib_r1, str(GenConanfile("zlib", "1.3.1")) + "\n# rev 1\n"),
        (zlib_r2, str(GenConanfile("zlib", "1.3.1")) + "\n# rev 2 <script>alert(1)</script>\n"),
    ):
        save_files(store.export(ref), {
            "conanfile.py": content,
            "sub/notes.txt": "nested note",
            "conan_export.tgz": "\x1f\x8b\x08\x00binarydata",
        })
        manifest = FileTreeManifest.create(store.export(ref))
        save(os.path.join(store.export(ref), CONAN_MANIFEST), repr(manifest))
        store.update_last_revision(ref)

    pkg_id = "pkgid0123456789abcdef0123456789abcdef01"
    pref1 = PkgReference(zlib_r2, pkg_id, "prev1111000000000000000000000001")
    pref2 = PkgReference(zlib_r2, pkg_id, "prev9999000000000000000000000002")
    conaninfo_txt = (
        "[settings]\n"
        "    arch=x86_64\n"
        "    build_type=Release\n"
        "    compiler=msvc\n"
        "    os=Windows\n"
    )
    for pref, marker in ((pref1, "old-tgz"), (pref2, "new-tgz")):
        save_files(store.package(pref), {
            CONANINFO: conaninfo_txt,
            "conan_package.tgz": marker,
        })
        manifest = FileTreeManifest.create(store.package(pref))
        save(os.path.join(store.package(pref), CONAN_MANIFEST), repr(manifest))
        store.update_last_package_revision(pref)

    # Header-only recipe with a single revision (no _revisions/ clutter)
    sol2_ref = RecipeReference("sol2", "3.5.0", None, None, "fd3c55a708ff1d23db3fe4e026f3af32")
    save_files(store.export(sol2_ref), {"conanfile.py": str(GenConanfile("sol2", "3.5.0"))})
    save(os.path.join(store.export(sol2_ref), CONAN_MANIFEST), repr(FileTreeManifest.create(store.export(sol2_ref))))
    store.update_last_revision(sol2_ref)
    sol2_pref = PkgReference(
        sol2_ref,
        "da39a3ee5e6b4b0d3255bfef95601890afd80709",
        "e45981d3fba1be44b0a0195ee8fa7bbd",
    )
    save_files(store.package(sol2_pref), {CONANINFO: "[settings]\n", "conan_package.tgz": "sol2-tgz"})
    save(os.path.join(store.package(sol2_pref), CONAN_MANIFEST), repr(FileTreeManifest.create(store.package(sol2_pref))))
    store.update_last_package_revision(sol2_pref)

    # Recipe with user/channel
    ssl_ref = RecipeReference("openssl", "3.2.0", "corp", "stable", "cccc3333000000000000000000000003")
    save_files(store.export(ssl_ref), {"conanfile.py": str(GenConanfile("openssl", "3.2.0"))})
    manifest = FileTreeManifest.create(store.export(ssl_ref))
    save(os.path.join(store.export(ssl_ref), CONAN_MANIFEST), repr(manifest))
    store.update_last_revision(ssl_ref)

    # Package literally named "v2" to prove zero collision with /v2/ API
    v2_ref = RecipeReference("v2", "1.0.0", None, None, "dddd4444000000000000000000000004")
    save_files(store.export(v2_ref), {"conanfile.py": str(GenConanfile("v2", "1.0.0"))})
    manifest = FileTreeManifest.create(store.export(v2_ref))
    save(os.path.join(store.export(v2_ref), CONAN_MANIFEST), repr(manifest))
    store.update_last_revision(v2_ref)


class TestConanServerUI:
    @pytest.fixture
    def public_app(self):
        store_dir = temp_folder()
        server, store = _build_server(store_dir, [("*/*@*/*", "*")])
        _populate_sample_store(store)
        return TestApp(server.root_app), store_dir

    def test_root_and_compact_hierarchy_browse(self, public_app):
        app, _ = public_app

        # Root index
        resp = app.get("/")
        assert resp.status_int == 200
        assert "Index of" in resp.text
        assert "/browse/openssl/" in resp.text
        assert "/browse/sol2/" in resp.text
        assert "/browse/zlib/" in resp.text
        assert "/browse/v2/" in resp.text
        assert "revisions.txt" not in resp.text

        # Level 2: Conan 2 without user/channel vs with user/channel
        resp = app.get("/browse/sol2/")
        assert resp.status_int == 200
        assert "3.5.0/" in resp.text
        assert "/browse/sol2/3.5.0/" in resp.text
        assert "_/_" not in resp.text

        resp = app.get("/browse/openssl/")
        assert resp.status_int == 200
        assert "3.2.0@corp/stable/" in resp.text
        assert "/browse/openssl/3.2.0/@corp/stable/" in resp.text

        # Single-revision package (sol2/3.5.0): goes directly to export/ & package/, no _revisions/ clutter
        resp = app.get("/browse/sol2/3.5.0/")
        assert resp.status_int == 200
        assert "/browse/sol2/3.5.0/export/" in resp.text
        assert "/browse/sol2/3.5.0/package/" in resp.text
        assert "_revisions/" not in resp.text

        # Package list uses 8-char short ID + header-only note + full hash in title
        resp = app.get("/browse/sol2/3.5.0/package/")
        assert resp.status_int == 200
        assert "/browse/sol2/3.5.0/package/da39a3ee/" in resp.text
        assert "header-only" in resp.text
        assert "da39a3ee5e6b4b0d3255bfef95601890afd80709" in resp.text

        # Short package URL goes directly to package files (no prev hash segment needed)
        resp = app.get("/browse/sol2/3.5.0/package/da39a3ee/")
        assert resp.status_int == 200
        assert "conaninfo.txt" in resp.text
        assert "conan_package.tgz" in resp.text
        assert "_revisions/" not in resp.text

        # Multi-revision package (zlib/1.3.1): shows export/, package/, AND _revisions/
        resp = app.get("/browse/zlib/1.3.1/")
        assert resp.status_int == 200
        assert "/browse/zlib/1.3.1/export/" in resp.text
        assert "/browse/zlib/1.3.1/package/" in resp.text
        assert "/browse/zlib/1.3.1/_revisions/" in resp.text
        assert "2 revisions" in resp.text

        # Recipe _revisions/ lists newest first with short 8-char IDs and latest badge
        resp = app.get("/browse/zlib/1.3.1/_revisions/")
        assert resp.status_int == 200
        assert "bbbb2222/" in resp.text
        assert "aaaa1111/" in resp.text
        assert resp.text.index("bbbb2222/") < resp.text.index("aaaa1111/")
        assert "latest" in resp.text
        assert "revisions.txt" not in resp.text
        assert ".lock" not in resp.text

        # Old recipe revision accessible via _revisions/aaaa1111/export/conanfile.py
        old_raw = app.get("/browse/zlib/1.3.1/_revisions/aaaa1111/export/conanfile.py")
        assert old_raw.status_int == 200
        assert "# rev 1" in old_raw.text

        # Latest export/ and subdir directly at /browse/zlib/1.3.1/export/
        resp = app.get("/browse/zlib/1.3.1/export/")
        assert resp.status_int == 200
        assert "conanfile.py?view=1" in resp.text
        assert "conanfile.py?download=1" in resp.text
        assert "sub/" in resp.text

        resp = app.get("/browse/zlib/1.3.1/export/sub/")
        assert resp.status_int == 200
        assert "notes.txt" in resp.text

        # Package IDs with settings summary and short ID
        resp = app.get("/browse/zlib/1.3.1/package/")
        assert resp.status_int == 200
        assert "/browse/zlib/1.3.1/package/pkgid012/" in resp.text
        assert "Windows / x86_64 / Release / msvc" in resp.text

        # Package with multiple PREVs shows latest files + _revisions/
        resp = app.get("/browse/zlib/1.3.1/package/pkgid012/")
        assert resp.status_int == 200
        assert "/browse/zlib/1.3.1/package/pkgid012/_revisions/" in resp.text
        assert "conaninfo.txt" in resp.text
        latest_pkg = app.get("/browse/zlib/1.3.1/package/pkgid012/conan_package.tgz")
        assert latest_pkg.body == b"new-tgz"

        # Package _revisions/ allows accessing older PREV
        resp = app.get("/browse/zlib/1.3.1/package/pkgid012/_revisions/")
        assert resp.status_int == 200
        assert "prev9999/" in resp.text
        assert "prev1111/" in resp.text
        old_pkg = app.get("/browse/zlib/1.3.1/package/pkgid012/_revisions/prev1111/conan_package.tgz")
        assert old_pkg.body == b"old-tgz"

        # Backwards compatibility: legacy full-hash URL still works
        legacy = app.get(
            "/browse/sol2/3.5.0/fd3c55a708ff1d23db3fe4e026f3af32/"
            "package/da39a3ee5e6b4b0d3255bfef95601890afd80709/"
            "e45981d3fba1be44b0a0195ee8fa7bbd/conan_package.tgz"
        )
        assert legacy.status_int == 200
        assert legacy.body == b"sol2-tgz"

    def test_directory_trailing_slash_redirect(self, public_app):
        app, _ = public_app
        resp = app.get("/browse/zlib/1.3.1")
        assert resp.status_int == 302
        assert resp.headers["Location"] == "/browse/zlib/1.3.1/"

    def test_file_preview_raw_and_download(self, public_app):
        app, _ = public_app
        file_url = "/browse/zlib/1.3.1/export/conanfile.py"

        # Inline preview escapes HTML safely
        preview = app.get(f"{file_url}?view=1")
        assert preview.status_int == 200
        assert "text/html" in preview.headers["Content-Type"]
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in preview.text
        assert "<script>alert(1)</script>" not in preview.text

        # Raw text response
        raw = app.get(file_url)
        assert raw.status_int == 200
        assert "text/plain" in raw.headers["Content-Type"]
        assert "# rev 2" in raw.text

        # Forced download response
        dl = app.get(f"{file_url}?download=1")
        assert dl.status_int == 200
        assert "attachment" in dl.headers["Content-Disposition"]
        assert "conanfile.py" in dl.headers["Content-Disposition"]

        # Binary file preview fallback (contains NUL byte)
        bin_preview = app.get("/browse/zlib/1.3.1/export/conan_export.tgz?view=1")
        assert bin_preview.status_int == 200
        assert "Binary file cannot be previewed inline" in bin_preview.text

        # Binary file direct download
        bin_dl = app.get("/browse/zlib/1.3.1/export/conan_export.tgz")
        assert bin_dl.status_int == 200
        assert "attachment" in bin_dl.headers["Content-Disposition"]

    def test_conan_api_v1_and_v2_unaffected(self, public_app):
        app, _ = public_app
        assert app.get("/v1/ping").status_int == 200
        assert app.get("/v2/ping").status_int == 200
        search = app.get("/v2/conans/search")
        assert search.status_int == 200
        assert "zlib/1.3.1" in search.json["results"]
        assert "v2/1.0.0" in search.json["results"]

        # Package named "v2" still browsable under /browse/v2/
        resp = app.get("/browse/v2/")
        assert resp.status_int == 200
        assert "1.0.0/" in resp.text

    def test_reverse_proxy_prefix(self, public_app):
        app, _ = public_app
        resp = app.get("/", headers={"X-Forwarded-Prefix": "/conan"})
        assert resp.status_int == 200
        assert 'href="/conan/browse/zlib/"' in resp.text
        assert 'href="/conan/_ui/login' in resp.text

        # Redirect preserves prefix
        redir = app.get("/browse/zlib", headers={"X-Forwarded-Prefix": "/conan/"})
        assert redir.status_int == 302
        assert redir.headers["Location"] == "/conan/browse/zlib/"

        # Malicious prefix ignored
        bad = app.get("/", headers={"X-Forwarded-Prefix": "http://evil.com"})
        assert bad.status_int == 200
        assert "evil.com" not in bad.text

    def test_path_traversal_and_internal_files_blocked(self, public_app):
        app, store_dir = public_app
        save(os.path.join(store_dir, "secret.txt"), "top-secret")

        # Encoded traversal segments
        for url in (
            "/browse/zlib/1.3.1/bbbb2222/export/%2e%2e/%2e%2e/secret.txt",
            "/browse/zlib/1.3.1/bbbb2222/export/D:secret.txt",
            "/browse/%2e%2e/",
        ):
            resp = app.get(url, expect_errors=True)
            assert resp.status_int in (403, 404)
            assert "top-secret" not in resp.text

        # Internal revisions.txt not directly accessible
        resp = app.get("/browse/zlib/1.3.1/revisions.txt", expect_errors=True)
        assert resp.status_int == 404

    def test_mixed_permissions_and_basic_auth(self):
        store_dir = temp_folder()
        # openssl restricted to alice; everything else public
        read_perms = [
            ("openssl/*@*/*", "alice"),
            ("*/*@*/*", "*"),
        ]
        server, store = _build_server(store_dir, read_perms)
        _populate_sample_store(store)
        app = TestApp(server.root_app)

        # Anonymous sees public zlib, does NOT see private openssl
        root = app.get("/")
        assert root.status_int == 200
        assert "zlib/" in root.text
        assert "openssl/" not in root.text
        assert "[login]" in root.text

        # Anonymous accessing restricted package directly gets 401 Basic Auth challenge
        unauth = app.get("/browse/openssl/", expect_errors=True)
        assert unauth.status_int == 401
        assert "Basic" in unauth.headers["WWW-Authenticate"]

        # Wrong password -> 401
        bad_pw = app.get("/", headers=_basic_header("alice", "wrong"), expect_errors=True)
        assert bad_pw.status_int == 401

        # Bob is authenticated, can see zlib, gets 403 on openssl
        bob_root = app.get("/", headers=_basic_header("bob", "bobpass"))
        assert bob_root.status_int == 200
        assert "user: bob" in bob_root.text
        assert "zlib/" in bob_root.text
        assert "openssl/" not in bob_root.text

        bob_denied = app.get("/browse/openssl/", headers=_basic_header("bob", "bobpass"), expect_errors=True)
        assert bob_denied.status_int == 403

        # Alice can see both zlib and openssl
        alice_root = app.get("/", headers=_basic_header("alice", "secret"))
        assert alice_root.status_int == 200
        assert "user: alice" in alice_root.text
        assert "openssl/" in alice_root.text
        assert "zlib/" in alice_root.text

        # Explicit login endpoint triggers 401 when anonymous, redirects safely when valid
        login_anon = app.get("/_ui/login?next=/browse/zlib/", expect_errors=True)
        assert login_anon.status_int == 401
        assert "Basic" in login_anon.headers["WWW-Authenticate"]

        login_ok = app.get("/_ui/login?next=/browse/zlib/", headers=_basic_header("alice", "secret"))
        assert login_ok.status_int == 302
        assert login_ok.headers["Location"] == "/browse/zlib/"

        # Open redirect prevented on next param
        login_evil = app.get("/_ui/login?next=//evil.com/phish", headers=_basic_header("alice", "secret"))
        assert login_evil.status_int == 302
        assert login_evil.headers["Location"] == "/"

    def test_fully_private_server_prompts_on_root(self):
        store_dir = temp_folder()
        server, store = _build_server(store_dir, [("*/*@*/*", "?")])
        _populate_sample_store(store)
        app = TestApp(server.root_app)

        # Anonymous visiting / immediately gets 401 Basic Auth challenge
        resp = app.get("/", expect_errors=True)
        assert resp.status_int == 401
        assert "Basic" in resp.headers["WWW-Authenticate"]

        # Authenticated user sees all packages
        ok = app.get("/", headers=_basic_header("alice", "secret"))
        assert ok.status_int == 200
        assert "zlib/" in ok.text
        assert "openssl/" in ok.text

    def test_empty_private_server_prompts_on_root(self):
        store_dir = temp_folder()
        server, _ = _build_server(store_dir, [("*/*@*/*", "?")])
        app = TestApp(server.root_app)

        resp = app.get("/", expect_errors=True)
        assert resp.status_int == 401

        ok = app.get("/", headers=_basic_header("alice", "secret"))
        assert ok.status_int == 200
        assert "(empty directory)" in ok.text


class TestCliLifecycle:
    def test_start_status_restart_stop(self):
        import socket
        import urllib.request
        from conan_server_ui import cli

        # Pick an ephemeral free port
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]

        server_dir = temp_folder()
        pid_file = os.path.join(server_dir, "conan_server_ui.pid")
        log_file = os.path.join(server_dir, "conan_server_ui.log")

        try:
            # Initially stopped -> status returns 3
            assert cli.main(["status", "-d", server_dir]) == 3

            # Start in background
            assert cli.main(["start", "-d", server_dir, "--host", "127.0.0.1", "--port", str(port)]) == 0
            assert os.path.isfile(pid_file)
            assert os.path.isfile(log_file)
            assert cli.main(["status", "-d", server_dir]) == 0

            # Duplicate start refused
            assert cli.main(["start", "-d", server_dir, "--host", "127.0.0.1", "--port", str(port)]) == 1

            # Verify live HTTP endpoint responds on / and /v2/ping (bypass any system proxy)
            import time
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            deadline = time.monotonic() + 5.0
            last_err = None
            while time.monotonic() < deadline:
                try:
                    with opener.open(f"http://127.0.0.1:{port}/", timeout=2) as resp:
                        assert resp.status == 200
                        body = resp.read().decode("utf-8")
                        assert "Index of" in body
                    last_err = None
                    break
                except Exception as exc:
                    last_err = exc
                    time.sleep(0.1)
            assert last_err is None, f"Server failed to respond: {last_err}"
            with opener.open(f"http://127.0.0.1:{port}/v2/ping", timeout=5) as resp:
                assert resp.status == 200

            # Restart gives a new running process
            old_pid = cli._read_pid(pid_file)
            assert cli.main(["restart", "-d", server_dir, "--host", "127.0.0.1", "--port", str(port)]) == 0
            new_pid = cli._read_pid(pid_file)
            assert new_pid is not None and new_pid != old_pid
            assert cli.main(["status", "-d", server_dir]) == 0

            # Stop cleans up process and PID file
            assert cli.main(["stop", "-d", server_dir]) == 0
            assert not os.path.exists(pid_file)
            assert cli.main(["status", "-d", server_dir]) == 3

            # Stopping again is a clean no-op
            assert cli.main(["stop", "-d", server_dir]) == 0
        finally:
            cli.main(["stop", "-d", server_dir, "--force"])

