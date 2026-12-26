import base64
from datetime import datetime, timezone
import html
import os
from typing import List, Optional
from urllib.parse import quote

from bottle import HTTPResponse, request, static_file

from conan import __version__ as CONAN_VERSION
try:
    from conan.internal.errors import (
        AuthenticationException,
        ForbiddenException,
        NotFoundException,
    )
except ImportError:  # older conan_server 2.x fallback
    from conans.errors import (
        AuthenticationException,
        ForbiddenException,
        NotFoundException,
    )
from conans.server.service.mime import get_mime_type

from conan_server_ui.browse import (
    MAX_PREVIEW_BYTES,
    Breadcrumb,
    BrowseService,
    DirectoryListing,
    FileResource,
)

UI_VERSION = "0.1.0"
AUTH_REALM = "Conan Server"


class _BasicAuthRequired(Exception):
    pass


def _sanitize_prefix(raw: Optional[str]) -> str:
    if not raw:
        return ""
    val = raw.strip()
    if not val or val == "/":
        return ""
    if any(c in val for c in ("\\", "\r", "\n", ":")):
        return ""
    if not val.startswith("/"):
        val = "/" + val
    val = val.rstrip("/")
    if "//" in val:
        return ""
    return val


def _get_base_prefix() -> str:
    fwd = request.headers.get("X-Forwarded-Prefix")
    if fwd:
        return _sanitize_prefix(fwd)
    return _sanitize_prefix(request.environ.get("SCRIPT_NAME", ""))


def _safe_next_url(raw_next: Optional[str], prefix: str) -> str:
    fallback = f"{prefix}/"
    if not raw_next:
        return fallback
    val = raw_next.strip()
    if not val.startswith("/") or val.startswith("//"):
        return fallback
    if any(c in val for c in ("\\", "\r", "\n")):
        return fallback
    if prefix and not (val == prefix or val.startswith(prefix + "/")):
        return fallback
    return val


def _authenticate_request(authenticator) -> Optional[str]:
    auth_header = request.headers.get("Authorization")
    if not auth_header:
        return None
    parts = auth_header.split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "basic":
        raise _BasicAuthRequired()
    try:
        raw_bytes = base64.b64decode(parts[1].strip())
        try:
            decoded = raw_bytes.decode("utf-8")
        except UnicodeDecodeError:
            decoded = raw_bytes.decode("latin-1")
        username, password = decoded.split(":", 1)
    except Exception:
        raise _BasicAuthRequired()

    if not authenticator.valid_user(username, password):
        raise _BasicAuthRequired()
    return username


def _format_mtime(ts: Optional[float]) -> tuple:
    if ts is None:
        return "-", "", 0
    dt = datetime.fromtimestamp(ts, tz=timezone.utc)
    return dt.strftime("%Y-%m-%d %H:%M"), dt.strftime("%Y-%m-%d %H:%M:%S UTC"), int(ts)


def _format_size(size: Optional[int]) -> tuple:
    if size is None:
        return "-", "", -1
    exact = f"{size:,} bytes"
    value = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024.0 or unit == "TB":
            if unit == "B":
                return f"{int(value)} B", exact, size
            return f"{value:.1f} {unit}", exact, size
        value /= 1024.0
    return f"{size} B", exact, size


_BASE_CSS = """
:root {
  --bg: #ffffff;
  --fg: #1b1f23;
  --muted: #6a737d;
  --border: #d8dee4;
  --hover: #f6f8fa;
  --link: #0969da;
  --link-visited: #5a32a3;
  --badge-bg: #eef2f6;
  --code-bg: #f6f8fa;
  --input-bg: #ffffff;
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg: #0d1117;
    --fg: #e6edf3;
    --muted: #8b949e;
    --border: #30363d;
    --hover: #161b22;
    --link: #58a6ff;
    --link-visited: #bc8cff;
    --badge-bg: #21262d;
    --code-bg: #161b22;
    --input-bg: #0d1117;
  }
}
* { box-sizing: border-box; }
body {
  margin: 0;
  padding: 20px 28px 32px;
  background: var(--bg);
  color: var(--fg);
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono", monospace;
  font-size: 14px;
  line-height: 1.5;
}
a { color: var(--link); text-decoration: none; }
a:hover { text-decoration: underline; }
a:visited { color: var(--link-visited); }
.topbar {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  justify-content: space-between;
  gap: 12px;
}
h1 {
  margin: 0;
  font-size: 18px;
  font-weight: 600;
  word-break: break-all;
}
.crumb-sep { color: var(--muted); padding: 0 2px; }
.controls {
  display: flex;
  align-items: center;
  gap: 12px;
  flex-wrap: wrap;
}
.filter-input {
  font: inherit;
  font-size: 13px;
  padding: 3px 8px;
  width: 210px;
  color: var(--fg);
  background: var(--input-bg);
  border: 1px solid var(--border);
  border-radius: 3px;
}
.filter-input:focus { outline: 1px solid var(--link); border-color: var(--link); }
.auth { font-size: 12px; color: var(--muted); white-space: nowrap; }
hr {
  border: 0;
  border-top: 1px solid var(--border);
  margin: 12px 0;
}
table.listing {
  width: 100%;
  border-collapse: collapse;
}
table.listing th, table.listing td {
  padding: 4px 8px;
  text-align: left;
  white-space: nowrap;
}
table.listing th {
  font-weight: 600;
  color: var(--muted);
  border-bottom: 1px solid var(--border);
  user-select: none;
}
table.listing th.sortable { cursor: pointer; }
table.listing th.sortable:hover { color: var(--fg); }
table.listing th.num, table.listing td.num { text-align: right; }
table.listing th.name-col, table.listing td.name-col { width: 100%; white-space: normal; word-break: break-all; }
table.listing tbody tr:hover { background: var(--hover); }
.note {
  margin-left: 10px;
  font-size: 12px;
  color: var(--muted);
}
.badge {
  margin-left: 8px;
  padding: 1px 5px;
  font-size: 11px;
  border-radius: 3px;
  background: var(--badge-bg);
  color: var(--muted);
}
.row-action {
  margin-left: 10px;
  font-size: 12px;
  color: var(--muted);
}
.empty {
  padding: 16px 8px;
  color: var(--muted);
}
.meta-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  font-size: 13px;
  color: var(--muted);
}
.actions { display: flex; gap: 12px; align-items: center; }
.btn-link {
  font: inherit;
  font-size: 13px;
  color: var(--link);
  background: none;
  border: 0;
  padding: 0;
  cursor: pointer;
}
.btn-link:hover { text-decoration: underline; }
.code-wrap {
  overflow-x: auto;
  background: var(--code-bg);
  border: 1px solid var(--border);
  border-radius: 3px;
}
table.code {
  width: 100%;
  border-collapse: collapse;
  font-size: 13px;
  line-height: 1.45;
}
table.code td { padding: 0 10px; vertical-align: top; }
table.code td.ln {
  width: 1%;
  text-align: right;
  color: var(--muted);
  user-select: none;
  border-right: 1px solid var(--border);
  padding-right: 10px;
}
table.code td.lc {
  white-space: pre;
}
footer {
  font-size: 12px;
  color: var(--muted);
}
"""

_LISTING_JS = """
(function () {
  var filter = document.getElementById('filter');
  var tbody = document.getElementById('entries');
  var emptyMatch = document.getElementById('empty-match');
  if (!tbody) return;

  function applyFilter() {
    if (!filter) return;
    var q = filter.value.trim().toLowerCase();
    var rows = tbody.querySelectorAll('tr.entry');
    var shown = 0;
    for (var i = 0; i < rows.length; i++) {
      var text = (rows[i].dataset.search || '').toLowerCase();
      var ok = !q || text.indexOf(q) !== -1;
      rows[i].style.display = ok ? '' : 'none';
      if (ok) shown++;
    }
    if (emptyMatch) {
      emptyMatch.style.display = (rows.length > 0 && shown === 0) ? '' : 'none';
    }
  }

  if (filter) {
    filter.addEventListener('input', applyFilter);
    document.addEventListener('keydown', function (e) {
      if (e.key === '/' && document.activeElement !== filter && !e.ctrlKey && !e.metaKey && !e.altKey) {
        e.preventDefault();
        filter.focus();
        filter.select();
      } else if (e.key === 'Escape' && document.activeElement === filter) {
        filter.value = '';
        applyFilter();
        filter.blur();
      }
    });
  }

  var headers = document.querySelectorAll('th.sortable');
  var currentKey = null;
  var currentAsc = true;

  for (var h = 0; h < headers.length; h++) {
    headers[h].addEventListener('click', function () {
      var key = this.dataset.sort;
      if (currentKey === key) {
        currentAsc = !currentAsc;
      } else {
        currentKey = key;
        currentAsc = (key === 'name');
      }
      var rows = Array.prototype.slice.call(tbody.querySelectorAll('tr.entry'));
      rows.sort(function (a, b) {
        var da = a.dataset.dir === '1' ? 0 : 1;
        var db = b.dataset.dir === '1' ? 0 : 1;
        if (da !== db) return da - db;
        var cmp = 0;
        if (key === 'name') {
          cmp = (a.dataset.name || '').localeCompare(b.dataset.name || '');
        } else if (key === 'mtime') {
          cmp = Number(a.dataset.mtime || 0) - Number(b.dataset.mtime || 0);
        } else if (key === 'size') {
          cmp = Number(a.dataset.size || -1) - Number(b.dataset.size || -1);
        }
        return currentAsc ? cmp : -cmp;
      });
      for (var i = 0; i < rows.length; i++) {
        tbody.appendChild(rows[i]);
      }
      for (var j = 0; j < headers.length; j++) {
        var base = headers[j].dataset.label;
        if (headers[j] === this) {
          headers[j].textContent = base + (currentAsc ? ' ▲' : ' ▼');
        } else {
          headers[j].textContent = base;
        }
      }
    });
  }
})();
"""


def _render_breadcrumbs(breadcrumbs: List[Breadcrumb]) -> str:
    if not breadcrumbs:
        return "/"
    parts = [f'<a href="{html.escape(breadcrumbs[0].href, quote=True)}">/</a>']
    for crumb in breadcrumbs[1:]:
        label = html.escape(crumb.label)
        href = html.escape(crumb.href, quote=True)
        parts.append(f'<a href="{href}">{label}</a>')
    if len(parts) == 1:
        return parts[0]
    return parts[0] + '<span class="crumb-sep">/</span>'.join(parts[1:])


def _render_auth_widget(auth_user: Optional[str], current_url: str, prefix: str) -> str:
    if auth_user:
        return f'<span class="auth">user: {html.escape(auth_user)}</span>'
    login_href = f"{prefix}/_ui/login?next={quote(current_url, safe='/?=&')}"
    return f'<span class="auth"><a href="{html.escape(login_href, quote=True)}">[login]</a></span>'


def _render_page(title: str, body: str, extra_js: str = "") -> str:
    script_block = f"<script>{extra_js}</script>" if extra_js else ""
    footer = f"conan_server {html.escape(CONAN_VERSION)} &middot; conan-server-ui {UI_VERSION}"
    return (
        "<!doctype html>\n"
        '<html lang="en">\n'
        "<head>\n"
        '<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"<title>{html.escape(title)}</title>\n"
        f"<style>{_BASE_CSS}</style>\n"
        "</head>\n"
        "<body>\n"
        f"{body}\n"
        "<hr>\n"
        f"<footer>{footer}</footer>\n"
        f"{script_block}\n"
        "</body>\n"
        "</html>\n"
    )


def _render_directory(
    listing: DirectoryListing,
    auth_user: Optional[str],
    current_url: str,
    prefix: str,
) -> str:
    crumb_html = _render_breadcrumbs(listing.breadcrumbs)
    auth_html = _render_auth_widget(auth_user, current_url, prefix)

    rows_html = []
    if listing.parent_href is not None:
        parent_href = html.escape(listing.parent_href, quote=True)
        rows_html.append(
            '<tr class="parent">'
            f'<td class="name-col"><a href="{parent_href}">../</a></td>'
            '<td class="num">-</td>'
            '<td class="num">-</td>'
            "</tr>"
        )

    for entry in listing.entries:
        mtime_str, mtime_title, mtime_num = _format_mtime(entry.mtime)
        size_str, size_title, size_num = _format_size(entry.size)
        href = html.escape(entry.href, quote=True)
        name = html.escape(entry.name)

        extras = ""
        if entry.note:
            if entry.note == "latest":
                extras += '<span class="badge">latest</span>'
            else:
                extras += f'<span class="note">{html.escape(entry.note)}</span>'
        if not entry.is_dir and entry.raw_href:
            dl_href = html.escape(f"{entry.raw_href}?download=1", quote=True)
            extras += f'<a class="row-action" href="{dl_href}">[download]</a>'

        search_key = html.escape(f"{entry.name} {entry.note} {entry.title}".strip(), quote=True)
        data_name = html.escape(entry.name.lower(), quote=True)
        name_title_attr = f' title="{html.escape(entry.title, quote=True)}"' if entry.title else ""
        mtime_attr = f' title="{html.escape(mtime_title, quote=True)}"' if mtime_title else ""
        size_attr = f' title="{html.escape(size_title, quote=True)}"' if size_title else ""

        rows_html.append(
            f'<tr class="entry" data-dir="{"1" if entry.is_dir else "0"}" '
            f'data-name="{data_name}" data-mtime="{mtime_num}" '
            f'data-size="{size_num}" data-search="{search_key}">'
            f'<td class="name-col"><a href="{href}"{name_title_attr}>{name}</a>{extras}</td>'
            f'<td class="num"{mtime_attr}>{html.escape(mtime_str)}</td>'
            f'<td class="num"{size_attr}>{html.escape(size_str)}</td>'
            "</tr>"
        )

    if not listing.entries:
        rows_html.append('<tr><td colspan="3" class="empty">(empty directory)</td></tr>')
    else:
        rows_html.append(
            '<tr id="empty-match" style="display:none">'
            '<td colspan="3" class="empty">(no matching entries)</td></tr>'
        )

    body = (
        '<div class="topbar">'
        f"<h1>Index of {crumb_html}</h1>"
        '<div class="controls">'
        '<input id="filter" class="filter-input" type="search" '
        'placeholder="Filter... (/)" aria-label="Filter directory entries" autocomplete="off">'
        f"{auth_html}"
        "</div>"
        "</div>"
        "<hr>"
        '<table class="listing">'
        "<thead><tr>"
        '<th class="name-col sortable" data-sort="name" data-label="Name">Name</th>'
        '<th class="num sortable" data-sort="mtime" data-label="Last Modified">Last Modified</th>'
        '<th class="num sortable" data-sort="size" data-label="Size">Size</th>'
        "</tr></thead>"
        f'<tbody id="entries">{"".join(rows_html)}</tbody>'
        "</table>"
    )
    return _render_page(f"Index of {listing.display_path}", body, extra_js=_LISTING_JS)


def _render_file_preview(
    resource: FileResource,
    auth_user: Optional[str],
    current_url: str,
    prefix: str,
) -> str:
    crumb_html = _render_breadcrumbs(resource.breadcrumbs)
    auth_html = _render_auth_widget(auth_user, current_url, prefix)
    mtime_str, mtime_title, _ = _format_mtime(resource.mtime)
    size_str, size_title, _ = _format_size(resource.size)

    raw_href = html.escape(resource.raw_href, quote=True)
    dl_href = html.escape(f"{resource.raw_href}?download=1", quote=True)
    parent_href = html.escape(resource.parent_href, quote=True)

    copy_js = ""
    copy_btn = ""
    if resource.size > MAX_PREVIEW_BYTES:
        content_html = (
            '<div class="empty">'
            f"File is too large for inline preview ({html.escape(size_str)}). "
            f'<a href="{dl_href}">Download file</a>'
            "</div>"
        )
    else:
        with open(resource.abs_path, "rb") as f:
            raw_bytes = f.read(MAX_PREVIEW_BYTES + 1)
        if b"\x00" in raw_bytes[:8192]:
            content_html = (
                '<div class="empty">'
                "Binary file cannot be previewed inline. "
                f'<a href="{dl_href}">Download file</a>'
                "</div>"
            )
        else:
            text = raw_bytes.decode("utf-8", errors="replace")
            lines = text.splitlines()
            if not lines:
                content_html = '<div class="empty">(empty file)</div>'
            else:
                code_rows = []
                for idx, line in enumerate(lines, 1):
                    code_rows.append(
                        f'<tr><td class="ln">{idx}</td>'
                        f'<td class="lc">{html.escape(line)}</td></tr>'
                    )
                content_html = (
                    '<div class="code-wrap">'
                    f'<table class="code" id="code-table"><tbody>{"".join(code_rows)}</tbody></table>'
                    "</div>"
                )
                copy_btn = '<button type="button" class="btn-link" id="copy-btn">[copy]</button>'
                copy_js = (
                    "(function(){var b=document.getElementById('copy-btn');"
                    "var t=document.getElementById('code-table');"
                    "if(!b||!t)return;b.addEventListener('click',function(){"
                    "var cells=t.querySelectorAll('td.lc'),out=[];"
                    "for(var i=0;i<cells.length;i++)out.push(cells[i].textContent);"
                    "navigator.clipboard.writeText(out.join('\\n')).then(function(){"
                    "b.textContent='[copied]';setTimeout(function(){b.textContent='[copy]';},1500);"
                    "});});})();"
                )

    body = (
        '<div class="topbar">'
        f"<h1>{crumb_html}</h1>"
        f'<div class="controls">{auth_html}</div>'
        "</div>"
        "<hr>"
        '<div class="meta-bar">'
        f'<span title="{html.escape(size_title, quote=True)} / {html.escape(mtime_title, quote=True)}">'
        f"{html.escape(size_str)} &middot; {html.escape(mtime_str)} UTC</span>"
        '<div class="actions">'
        f'<a href="{parent_href}">[back]</a>'
        f'<a href="{raw_href}">[raw]</a>'
        f'<a href="{dl_href}">[download]</a>'
        f"{copy_btn}"
        "</div>"
        "</div>"
        "<hr>"
        f"{content_html}"
    )
    return _render_page(resource.display_path, body, extra_js=copy_js)


def _render_error(
    status: str,
    heading: str,
    message: str,
    prefix: str,
    auth_user: Optional[str] = None,
    extra_headers: Optional[dict] = None,
) -> HTTPResponse:
    root_href = html.escape(f"{prefix}/", quote=True)
    auth_html = _render_auth_widget(auth_user, f"{prefix}/", prefix)
    body = (
        '<div class="topbar">'
        f"<h1>{html.escape(heading)}</h1>"
        f'<div class="controls">{auth_html}</div>'
        "</div>"
        "<hr>"
        f"<p>{html.escape(message)}</p>"
        f'<p><a href="{root_href}">&larr; Back to Index of /</a></p>'
    )
    headers = {"Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store"}
    if extra_headers:
        headers.update(extra_headers)
    return HTTPResponse(
        body=_render_page(heading, body),
        status=status,
        headers=headers,
    )


def _unauthorized_response(prefix: str) -> HTTPResponse:
    return _render_error(
        status="401 Unauthorized",
        heading="401 Unauthorized",
        message="Authentication is required to access this resource.",
        prefix=prefix,
        auth_user=None,
        extra_headers={"WWW-Authenticate": f'Basic realm="{AUTH_REALM}"'},
    )


def attach_ui(server) -> None:
    """Attach the minimalist nginx-style directory browser routes to a ConanServer instance."""
    root_app = server.root_app
    if getattr(root_app, "_conan_server_ui_attached", False):
        return

    authorizer = server.api_v2.authorizer
    authenticator = server.api_v2.authenticator
    server_store = server.api_v2.server_store
    browse_service = BrowseService(authorizer, server_store)

    def _serve_browse(raw_path: str, require_trailing_slash: bool):
        prefix = _get_base_prefix()
        try:
            auth_user = _authenticate_request(authenticator)
        except _BasicAuthRequired:
            return _unauthorized_response(prefix)

        segments = [seg for seg in raw_path.split("/") if seg]
        try:
            result = browse_service.resolve(segments, auth_user, prefix=prefix)
        except AuthenticationException:
            return _unauthorized_response(prefix)
        except ForbiddenException as exc:
            return _render_error("403 Forbidden", "403 Forbidden", str(exc) or "Permission denied.", prefix, auth_user)
        except NotFoundException as exc:
            return _render_error("404 Not Found", "404 Not Found", str(exc) or "Resource not found.", prefix, auth_user)

        if isinstance(result, DirectoryListing):
            if require_trailing_slash and not request.path.endswith("/"):
                encoded_path = quote(request.path, safe="/@")
                target = f"{prefix}{encoded_path}/"
                if request.query_string:
                    target = f"{target}?{request.query_string}"
                return HTTPResponse(status=302, headers={"Location": target})
            current_url = f"{prefix}{request.path}"
            if request.query_string:
                current_url = f"{current_url}?{request.query_string}"
            html_body = _render_directory(result, auth_user, current_url, prefix)
            return HTTPResponse(
                body=html_body,
                status=200,
                headers={"Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-cache"},
            )

        # FileResource
        if request.query.get("view") == "1":
            current_url = f"{prefix}{request.path}?view=1"
            html_body = _render_file_preview(result, auth_user, current_url, prefix)
            return HTTPResponse(
                body=html_body,
                status=200,
                headers={"Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-cache"},
            )

        force_download = request.query.get("download") == "1"
        if force_download:
            return static_file(
                os.path.basename(result.abs_path),
                root=os.path.dirname(result.abs_path),
                mimetype=get_mime_type(result.abs_path),
                download=result.filename,
            )
        if result.previewable:
            return static_file(
                os.path.basename(result.abs_path),
                root=os.path.dirname(result.abs_path),
                mimetype="text/plain; charset=utf-8",
            )
        return static_file(
            os.path.basename(result.abs_path),
            root=os.path.dirname(result.abs_path),
            mimetype=get_mime_type(result.abs_path),
            download=result.filename,
        )

    @root_app.route("/", method=["GET"])
    def ui_root():
        return _serve_browse("", require_trailing_slash=False)

    @root_app.route("/browse", method=["GET"])
    @root_app.route("/browse/", method=["GET"])
    def ui_browse_root():
        return _serve_browse("", require_trailing_slash=True)

    @root_app.route("/browse/<path:path>", method=["GET"])
    def ui_browse_path(path):
        return _serve_browse(path, require_trailing_slash=True)

    @root_app.route("/_ui/login", method=["GET"])
    def ui_login():
        prefix = _get_base_prefix()
        try:
            auth_user = _authenticate_request(authenticator)
        except _BasicAuthRequired:
            return _unauthorized_response(prefix)
        if not auth_user:
            return _unauthorized_response(prefix)
        target = _safe_next_url(request.query.get("next"), prefix)
        return HTTPResponse(status=302, headers={"Location": target, "Cache-Control": "no-store"})

    root_app._conan_server_ui_attached = True
