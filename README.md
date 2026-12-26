# conan-server-ui

Minimalist nginx-style directory browser add-on for `conan_server` — zero frontend build step, zero extra runtime dependencies, and completely decoupled from upstream `conan_server` source.

## Features

- **Compact Conan logical hierarchy**: `name/` → `version[@user/channel]/` → directly into latest `export/` & `package/` → 8-char short `package_id/` → package files (hides internal `revisions.txt`/`.lock`, shows `_revisions/` automatically when multiple revisions exist, and stays backwards-compatible with full-hash URLs).
- **Minimalist nginx autoindex UI**: monospace layout, automatic light/dark mode, clickable breadcrumbs, instant filter (`/` shortcut), clickable column sorting, `latest` revision tag, and `os / arch / build_type / compiler` (or `header-only`) summary for `package_id` directories.
- **Inline text preview & download**: preview text files (`conanfile.py`, `conaninfo.txt`, `conanmanifest.txt`, etc. ≤ 1 MiB) with line numbers, `[raw]`, `[download]`, and `[copy]`; direct download for archives/binaries.
- **Server permissions & HTTP Basic Auth**: reuses `server.conf` `[read_permissions]`, `[users]`, and custom authenticator/authorizer plugins.
- **Built-in lifecycle CLI**: `start` / `stop` / `restart` / `status` daemon commands plus foreground mode and WSGI entry point.
- **Reverse-proxy ready**: respects `SCRIPT_NAME` and `X-Forwarded-Prefix` headers.

## Install

```bash
pip install conan-server-ui
```

Or install into an offline environment that already has `conan-server`:

```bash
pip install --no-deps conan_server_ui-0.1.0-py3-none-any.whl
```

## Usage

### CLI (drop-in replacement for `conan_server`)

```bash
# Background daemon management (PID & log stored in <server_dir>/)
conan_server_ui start
conan_server_ui status
conan_server_ui restart
conan_server_ui stop

# With custom server directory / host / port / log file
conan_server_ui start -d /path/to/conan_server_home --host 0.0.0.0 --port 9300
conan_server_ui stop -d /path/to/conan_server_home

# Foreground mode (compatible with official conan_server CLI)
conan_server_ui
conan_server_ui run -d /path/to/conan_server_home --port 9300
```

### WSGI (gunicorn / waitress / uwsgi)

```bash
gunicorn -w 4 -b 0.0.0.0:9300 conan_server_ui.wsgi:app
```

### Reverse proxy example (nginx subpath `/conan/`)

```nginx
location /conan/ {
    proxy_pass http://127.0.0.1:9300/;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-Prefix /conan;
}
```

## Development & Publishing

```bash
# Run tests against installed conan-server
pytest

# Build sdist & wheel
uv build

# Publish to PyPI
uv publish --token "pypi-..." dist/*
```
