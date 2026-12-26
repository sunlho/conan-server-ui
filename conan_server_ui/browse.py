import ntpath
import os
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple, Union
from urllib.parse import quote

from conan.api.model import PkgReference, RecipeReference
try:
    from conan.internal.errors import (
        AuthenticationException,
        ForbiddenException,
        NotFoundException,
        PackageNotFoundException,
        RecipeNotFoundException,
    )
except ImportError:  # older conan_server 2.x fallback
    from conans.errors import (
        AuthenticationException,
        ForbiddenException,
        NotFoundException,
        PackageNotFoundException,
        RecipeNotFoundException,
    )
try:
    from conan.internal.paths import CONANINFO
except ImportError:
    CONANINFO = "conaninfo.txt"

from conans.server.store.server_store import (
    REVISIONS_FILE,
    SERVER_EXPORT_FOLDER,
    SERVER_PACKAGES_FOLDER,
    ServerStore,
)
from conans.server.utils.files import list_folder_subdirs

MAX_PREVIEW_BYTES = 1024 * 1024  # 1 MiB
REVISIONS_SEGMENT = "_revisions"
SHORT_ID_LEN = 8
HEADER_ONLY_PKG_ID = "da39a3ee5e6b4b0d3255bfef95601890afd80709"

TEXT_FILENAMES = frozenset({
    "conanfile.py",
    "conaninfo.txt",
    "conanmanifest.txt",
    "cmakelists.txt",
    "makefile",
    "readme",
    "license",
    "dockerfile",
})

TEXT_EXTENSIONS = frozenset({
    ".py", ".txt", ".md", ".rst", ".json", ".yml", ".yaml", ".toml",
    ".ini", ".cfg", ".conf", ".cmake", ".h", ".hh", ".hpp", ".hxx",
    ".c", ".cc", ".cpp", ".cxx", ".sh", ".bash", ".bat", ".cmd", ".ps1",
    ".xml", ".html", ".htm", ".css", ".js", ".csv", ".log", ".patch",
    ".diff", ".pc", ".in",
})

_IGNORED_INTERNAL_FILES = frozenset({REVISIONS_FILE, f"{REVISIONS_FILE}.lock"})


@dataclass
class Breadcrumb:
    label: str
    href: str


@dataclass
class BrowseEntry:
    name: str
    href: str
    is_dir: bool
    size: Optional[int] = None
    mtime: Optional[float] = None
    note: str = ""
    title: str = ""
    previewable: bool = False
    raw_href: Optional[str] = None


@dataclass
class DirectoryListing:
    display_path: str
    breadcrumbs: List[Breadcrumb]
    parent_href: Optional[str]
    entries: List[BrowseEntry]


@dataclass
class FileResource:
    abs_path: str
    filename: str
    size: int
    mtime: float
    display_path: str
    breadcrumbs: List[Breadcrumb]
    parent_href: str
    raw_href: str
    previewable: bool


def _quote_seg(segment: str) -> str:
    return quote(segment, safe="")


def _ref_display(ref: RecipeReference) -> str:
    if ref.user and ref.channel:
        return f"{ref.version}@{ref.user}/{ref.channel}"
    return str(ref.version)


def _ref_base_href(ref: RecipeReference, prefix: str = "") -> str:
    name_seg = _quote_seg(ref.name)
    ver_seg = _quote_seg(str(ref.version))
    if ref.user and ref.channel:
        user_seg = "@" + _quote_seg(ref.user)
        chan_seg = _quote_seg(ref.channel)
        return f"{prefix}/browse/{name_seg}/{ver_seg}/{user_seg}/{chan_seg}/"
    return f"{prefix}/browse/{name_seg}/{ver_seg}/"


def _is_previewable_file(filename: str, size: int) -> bool:
    if size > MAX_PREVIEW_BYTES:
        return False
    lower = filename.lower()
    if lower in TEXT_FILENAMES:
        return True
    _, ext = os.path.splitext(lower)
    return ext in TEXT_EXTENSIONS


def _safe_mtime(path: str) -> Optional[float]:
    try:
        return os.path.getmtime(path)
    except OSError:
        return None


def _safe_stat(path: str) -> Tuple[Optional[int], Optional[float]]:
    try:
        st = os.stat(path)
        return st.st_size, st.st_mtime
    except OSError:
        return None, None


def _ensure_within_base(base_dir: str, target_path: str) -> str:
    real_base = os.path.realpath(base_dir)
    real_target = os.path.realpath(target_path)
    try:
        common = os.path.commonpath([real_base, real_target])
    except ValueError:
        raise ForbiddenException("Invalid file path")
    if common != real_base:
        raise ForbiddenException("Invalid file path")
    return real_target


def _is_plain_component(value: str) -> bool:
    return (
        value not in ("", ".", "..")
        and "/" not in value
        and "\\" not in value
        and "\0" not in value
    )


def _check_component(value: Optional[str]) -> Optional[str]:
    if value is not None and not _is_plain_component(value):
        raise ForbiddenException(f"Invalid reference field: '{value}'")
    return value


def _check_filename(filename: str) -> str:
    if ntpath.splitdrive(filename)[0]:
        raise ForbiddenException(f"Invalid file path: '{filename}'")
    if not all(_is_plain_component(part) for part in filename.split("/")):
        raise ForbiddenException(f"Invalid file path: '{filename}'")
    return filename


def _validate_subpath(sub_segments: List[str]) -> str:
    if not sub_segments:
        return ""
    joined = "/".join(sub_segments)
    _check_filename(joined)
    return joined


def _short_id_map(full_ids: List[str], min_len: int = SHORT_ID_LEN) -> Dict[str, str]:
    """Map each full ID to the shortest unique prefix (>= min_len)."""
    unique = list(dict.fromkeys(full_ids))
    result = {}
    for fid in unique:
        if len(fid) <= min_len:
            result[fid] = fid
            continue
        chosen = fid
        for length in (min_len, 12, 16, 24, len(fid)):
            prefix = fid[:length]
            if sum(1 for other in unique if other.startswith(prefix)) == 1:
                chosen = prefix
                break
        result[fid] = chosen
    return result


def _resolve_id_prefix(candidate: str, valid_ids: List[str]) -> Optional[str]:
    if candidate in valid_ids:
        return candidate
    if len(candidate) < 4:
        return None
    matches = [vid for vid in valid_ids if vid.startswith(candidate)]
    if len(matches) == 1:
        return matches[0]
    return None


def _summarize_package_info(server_store: ServerStore, ref: RecipeReference, package_id: str) -> str:
    """Extract a short human-readable settings summary from conaninfo.txt if available."""
    try:
        pref = PkgReference(ref, package_id)
        latest = server_store.get_last_package_revision(pref)
        if not latest:
            return "header-only" if package_id == HEADER_ONLY_PKG_ID else ""
        info_path = os.path.join(server_store.package(latest), CONANINFO)
        if not os.path.isfile(info_path) or os.path.getsize(info_path) > 65536:
            return "header-only" if package_id == HEADER_ONLY_PKG_ID else ""
        settings = {}
        in_settings = False
        with open(info_path, "r", encoding="utf-8", errors="replace") as f:
            for raw_line in f:
                line = raw_line.strip()
                if not line:
                    continue
                if line.startswith("[") and line.endswith("]"):
                    in_settings = (line.lower() == "[settings]")
                    continue
                if in_settings and "=" in line:
                    k, v = line.split("=", 1)
                    settings[k.strip()] = v.strip()
        parts = [settings[k] for k in ("os", "arch", "build_type", "compiler") if k in settings]
        if parts:
            return " / ".join(parts)
        return "header-only" if package_id == HEADER_ONLY_PKG_ID else ""
    except Exception:
        return "header-only" if package_id == HEADER_ONLY_PKG_ID else ""


class BrowseService:
    """Read-only logical Conan directory browser respecting server permissions."""

    def __init__(self, authorizer, server_store: ServerStore):
        self._authorizer = authorizer
        self._server_store = server_store

    def _discover_all_recipes(self) -> List[RecipeReference]:
        store_dir = self._server_store.store
        if not os.path.isdir(store_dir):
            return []
        subdirs = list_folder_subdirs(basedir=store_dir, level=5)

        def underscore_to_none(field: str) -> Optional[str]:
            return field if field != "_" else None

        refs = set()
        for folder in subdirs:
            fields_dir = [underscore_to_none(d) for d in folder.split("/")]
            if len(fields_dir) != 5:
                continue
            name, version, user, channel, _ = fields_dir
            if not name or not version:
                continue
            try:
                ref = RecipeReference(name, version, user, channel, revision=None)
                refs.add(ref)
            except Exception:
                continue
        return sorted(refs)

    def _filter_readable_refs(
        self, refs: List[RecipeReference], auth_user: Optional[str]
    ) -> Tuple[List[RecipeReference], bool, bool]:
        readable = []
        saw_auth_error = False
        saw_forbidden = False
        for ref in refs:
            try:
                self._authorizer.check_read_conan(auth_user, ref)
                readable.append(ref)
            except AuthenticationException:
                saw_auth_error = True
            except ForbiddenException:
                saw_forbidden = True
        return readable, saw_auth_error, saw_forbidden

    def _probe_anonymous_read(self) -> None:
        probe_ref = RecipeReference("_conan_ui_probe", "0.0")
        self._authorizer.check_read_conan(None, probe_ref)

    def _latest_ref_mtime(self, ref: RecipeReference) -> Optional[float]:
        try:
            rev = self._server_store.get_last_revision(ref)
            if rev and rev.time is not None:
                return float(rev.time)
        except Exception:
            pass
        return _safe_mtime(self._server_store.conan_revisions_root(ref))

    def _root_href(self, prefix: str) -> str:
        return f"{prefix}/"

    def _get_recipe_revisions_ordered(self, ref_norev: RecipeReference) -> List[Tuple[str, Optional[float]]]:
        """Return [(rrev, mtime), ...] newest first for existing revision folders."""
        root = self._server_store.conan_revisions_root(ref_norev)
        if not os.path.isdir(root):
            return []
        ordered = []
        try:
            revs = self._server_store.get_recipe_revisions_references(ref_norev)
        except RecipeNotFoundException:
            revs = []

        if revs:
            for rev in revs:
                rev_dir = os.path.join(root, rev.revision)
                if os.path.isdir(rev_dir):
                    mtime = float(rev.time) if rev.time is not None else _safe_mtime(rev_dir)
                    ordered.append((rev.revision, mtime))
            return ordered

        for entry_name in sorted(os.listdir(root), reverse=True):
            full = os.path.join(root, entry_name)
            if os.path.isdir(full):
                ordered.append((entry_name, _safe_mtime(full)))
        return ordered

    def _get_package_revisions_ordered(
        self, ref: RecipeReference, package_id: str
    ) -> List[Tuple[str, Optional[float]]]:
        """Return [(prev, mtime), ...] newest first for existing package revision folders."""
        pkg_root = os.path.join(self._server_store.packages(ref), package_id)
        if not os.path.isdir(pkg_root):
            return []
        pref = PkgReference(ref, package_id)
        ordered = []
        try:
            prefs = self._server_store.get_package_revisions_references(pref)
        except PackageNotFoundException:
            prefs = []

        if prefs:
            for p in prefs:
                prev_dir = os.path.join(pkg_root, p.revision)
                if os.path.isdir(prev_dir):
                    mtime = float(p.timestamp) if p.timestamp is not None else _safe_mtime(prev_dir)
                    ordered.append((p.revision, mtime))
            return ordered

        for entry_name in sorted(os.listdir(pkg_root), reverse=True):
            full = os.path.join(pkg_root, entry_name)
            if os.path.isdir(full):
                ordered.append((entry_name, _safe_mtime(full)))
        return ordered

    def list_packages(self, auth_user: Optional[str], prefix: str = "") -> DirectoryListing:
        all_refs = self._discover_all_recipes()
        readable, saw_auth_error, _ = self._filter_readable_refs(all_refs, auth_user)

        if not readable and auth_user is None:
            if saw_auth_error:
                raise AuthenticationException("Authentication required")
            if not all_refs:
                try:
                    self._probe_anonymous_read()
                except ForbiddenException:
                    pass

        by_name = {}
        for ref in readable:
            info = by_name.setdefault(ref.name, {"count": 0, "mtime": None})
            info["count"] += 1
            mtime = self._latest_ref_mtime(ref)
            if mtime is not None and (info["mtime"] is None or mtime > info["mtime"]):
                info["mtime"] = mtime

        entries = []
        for name in sorted(by_name.keys(), key=lambda s: s.lower()):
            info = by_name[name]
            count = info["count"]
            note = f"{count} version" if count == 1 else f"{count} versions"
            entries.append(
                BrowseEntry(
                    name=f"{name}/",
                    href=f"{prefix}/browse/{_quote_seg(name)}/",
                    is_dir=True,
                    size=None,
                    mtime=info["mtime"],
                    note=note,
                )
            )

        return DirectoryListing(
            display_path="/",
            breadcrumbs=[Breadcrumb(label="/", href=self._root_href(prefix))],
            parent_href=None,
            entries=entries,
        )

    def list_references(
        self, name: str, auth_user: Optional[str], prefix: str = ""
    ) -> DirectoryListing:
        _check_component(name)
        all_refs = [r for r in self._discover_all_recipes() if r.name == name]
        if not all_refs:
            if auth_user is None:
                try:
                    self._authorizer.check_read_conan(None, RecipeReference(name, "0.0"))
                except ForbiddenException:
                    pass
            raise NotFoundException(f"Package '{name}' not found")

        readable, saw_auth_error, saw_forbidden = self._filter_readable_refs(all_refs, auth_user)
        if not readable:
            if saw_auth_error:
                raise AuthenticationException("Authentication required")
            if saw_forbidden:
                raise ForbiddenException("Permission denied")
            raise NotFoundException(f"Package '{name}' not found")

        entries = []
        for ref in sorted(readable, key=lambda r: _ref_display(r).lower()):
            revs = self._get_recipe_revisions_ordered(ref)
            note = ""
            if len(revs) > 1:
                note = f"{len(revs)} revs"
            entries.append(
                BrowseEntry(
                    name=f"{_ref_display(ref)}/",
                    href=_ref_base_href(ref, prefix),
                    is_dir=True,
                    size=None,
                    mtime=self._latest_ref_mtime(ref),
                    note=note,
                )
            )

        breadcrumbs = [
            Breadcrumb(label="/", href=self._root_href(prefix)),
            Breadcrumb(label=name, href=f"{prefix}/browse/{_quote_seg(name)}/"),
        ]
        return DirectoryListing(
            display_path=f"/{name}/",
            breadcrumbs=breadcrumbs,
            parent_href=self._root_href(prefix),
            entries=entries,
        )

    def _recipe_breadcrumbs(self, ref: RecipeReference, prefix: str) -> List[Breadcrumb]:
        return [
            Breadcrumb(label="/", href=self._root_href(prefix)),
            Breadcrumb(label=ref.name, href=f"{prefix}/browse/{_quote_seg(ref.name)}/"),
            Breadcrumb(label=_ref_display(ref), href=_ref_base_href(ref, prefix)),
        ]

    def _list_recipe_revisions(
        self, ref_norev: RecipeReference, auth_user: Optional[str], prefix: str
    ) -> DirectoryListing:
        self._authorizer.check_read_conan(auth_user, ref_norev)
        revs = self._get_recipe_revisions_ordered(ref_norev)
        if not revs:
            raise RecipeNotFoundException(ref_norev)

        ref_href = _ref_base_href(ref_norev, prefix)
        revs_href = f"{ref_href}{REVISIONS_SEGMENT}/"
        short_map = _short_id_map([r[0] for r in revs])

        entries = []
        for idx, (rrev, mtime) in enumerate(revs):
            short_id = short_map[rrev]
            entries.append(
                BrowseEntry(
                    name=f"{short_id}/",
                    href=f"{revs_href}{_quote_seg(short_id)}/",
                    is_dir=True,
                    size=None,
                    mtime=mtime,
                    note="latest" if idx == 0 else "",
                    title=rrev,
                )
            )

        breadcrumbs = self._recipe_breadcrumbs(ref_norev, prefix) + [
            Breadcrumb(label=REVISIONS_SEGMENT, href=revs_href),
        ]
        return DirectoryListing(
            display_path=f"/{ref_norev.name}/{_ref_display(ref_norev)}/{REVISIONS_SEGMENT}/",
            breadcrumbs=breadcrumbs,
            parent_href=ref_href,
            entries=entries,
        )

    def _list_revision_root(
        self,
        ref: RecipeReference,
        auth_user: Optional[str],
        rev_href: str,
        rev_display: str,
        rev_breadcrumbs: List[Breadcrumb],
        parent_href: str,
        show_revisions_link: bool = False,
        total_revs: int = 1,
    ) -> DirectoryListing:
        self._authorizer.check_read_conan(auth_user, ref)
        base_dir = self._server_store.base_folder(ref)
        if not os.path.isdir(base_dir):
            raise RecipeNotFoundException(ref)

        entries = []
        export_dir = self._server_store.export(ref)
        if os.path.isdir(export_dir):
            entries.append(
                BrowseEntry(
                    name=f"{SERVER_EXPORT_FOLDER}/",
                    href=f"{rev_href}{SERVER_EXPORT_FOLDER}/",
                    is_dir=True,
                    size=None,
                    mtime=_safe_mtime(export_dir),
                    note="recipe files",
                )
            )

        packages_dir = self._server_store.packages(ref)
        if os.path.isdir(packages_dir):
            pkg_ids = list_folder_subdirs(packages_dir, level=1)
            note = f"{len(pkg_ids)} pkg" if len(pkg_ids) == 1 else f"{len(pkg_ids)} pkgs"
            entries.append(
                BrowseEntry(
                    name=f"{SERVER_PACKAGES_FOLDER}/",
                    href=f"{rev_href}{SERVER_PACKAGES_FOLDER}/",
                    is_dir=True,
                    size=None,
                    mtime=_safe_mtime(packages_dir),
                    note=note,
                )
            )

        if show_revisions_link and total_revs > 1:
            entries.append(
                BrowseEntry(
                    name=f"{REVISIONS_SEGMENT}/",
                    href=f"{rev_href}{REVISIONS_SEGMENT}/",
                    is_dir=True,
                    size=None,
                    mtime=_safe_mtime(self._server_store.conan_revisions_root(
                        RecipeReference(ref.name, ref.version, ref.user, ref.channel, revision=None)
                    )),
                    note=f"{total_revs} revisions",
                )
            )

        return DirectoryListing(
            display_path=rev_display,
            breadcrumbs=rev_breadcrumbs,
            parent_href=parent_href,
            entries=entries,
        )

    def _list_package_ids(
        self,
        ref: RecipeReference,
        auth_user: Optional[str],
        rev_href: str,
        rev_display: str,
        rev_breadcrumbs: List[Breadcrumb],
    ) -> DirectoryListing:
        self._authorizer.check_read_conan(auth_user, ref)
        packages_dir = self._server_store.packages(ref)
        if not os.path.isdir(packages_dir):
            raise NotFoundException("Packages folder not found")

        pkgs_href = f"{rev_href}{SERVER_PACKAGES_FOLDER}/"
        pkg_ids = sorted(list_folder_subdirs(packages_dir, level=1))
        short_map = _short_id_map(pkg_ids)

        entries = []
        for package_id in pkg_ids:
            pkg_dir = os.path.join(packages_dir, package_id)
            short_id = short_map[package_id]
            summary = _summarize_package_info(self._server_store, ref, package_id)
            entries.append(
                BrowseEntry(
                    name=f"{short_id}/",
                    href=f"{pkgs_href}{_quote_seg(short_id)}/",
                    is_dir=True,
                    size=None,
                    mtime=_safe_mtime(pkg_dir),
                    note=summary,
                    title=package_id,
                )
            )

        breadcrumbs = list(rev_breadcrumbs) + [
            Breadcrumb(label=SERVER_PACKAGES_FOLDER, href=pkgs_href),
        ]
        return DirectoryListing(
            display_path=f"{rev_display}{SERVER_PACKAGES_FOLDER}/",
            breadcrumbs=breadcrumbs,
            parent_href=rev_href,
            entries=entries,
        )

    def _list_package_revisions(
        self,
        ref: RecipeReference,
        package_id: str,
        auth_user: Optional[str],
        pkg_id_href: str,
        pkg_id_display: str,
        pkg_id_breadcrumbs: List[Breadcrumb],
    ) -> DirectoryListing:
        pref = PkgReference(ref, package_id)
        self._authorizer.check_read_package(auth_user, pref)

        prevs = self._get_package_revisions_ordered(ref, package_id)
        if not prevs:
            raise PackageNotFoundException(pref)

        revs_href = f"{pkg_id_href}{REVISIONS_SEGMENT}/"
        short_map = _short_id_map([p[0] for p in prevs])

        entries = []
        for idx, (prev_id, mtime) in enumerate(prevs):
            short_id = short_map[prev_id]
            entries.append(
                BrowseEntry(
                    name=f"{short_id}/",
                    href=f"{revs_href}{_quote_seg(short_id)}/",
                    is_dir=True,
                    size=None,
                    mtime=mtime,
                    note="latest" if idx == 0 else "",
                    title=prev_id,
                )
            )

        breadcrumbs = list(pkg_id_breadcrumbs) + [
            Breadcrumb(label=REVISIONS_SEGMENT, href=revs_href),
        ]
        return DirectoryListing(
            display_path=f"{pkg_id_display}{REVISIONS_SEGMENT}/",
            breadcrumbs=breadcrumbs,
            parent_href=pkg_id_href,
            entries=entries,
        )

    def _browse_fs_tree(
        self,
        base_dir: str,
        sub_segments: List[str],
        base_href: str,
        base_display: str,
        base_breadcrumbs: List[Breadcrumb],
        parent_of_base: str,
        extra_root_entries: Optional[List[BrowseEntry]] = None,
    ) -> Union[DirectoryListing, FileResource]:
        if not os.path.isdir(base_dir):
            raise NotFoundException("Folder not found")

        rel = _validate_subpath(sub_segments)
        target = os.path.join(base_dir, *sub_segments) if rel else base_dir
        real_target = _ensure_within_base(base_dir, target)

        if not os.path.exists(real_target):
            raise NotFoundException("Path not found")

        breadcrumbs = list(base_breadcrumbs)
        running_href = base_href
        for seg in sub_segments:
            running_href = f"{running_href}{_quote_seg(seg)}/"
            breadcrumbs.append(Breadcrumb(label=seg, href=running_href))

        if os.path.isfile(real_target):
            filename = sub_segments[-1]
            if filename in _IGNORED_INTERNAL_FILES or filename.endswith(".lock"):
                raise NotFoundException("File not found")
            size, mtime = _safe_stat(real_target)
            file_href = base_href + "/".join(_quote_seg(s) for s in sub_segments)
            breadcrumbs[-1] = Breadcrumb(label=filename, href=file_href)
            parent_href = (
                base_href + "".join(f"{_quote_seg(s)}/" for s in sub_segments[:-1])
                if len(sub_segments) > 1
                else base_href
            )
            display_path = base_display + "/".join(sub_segments)
            return FileResource(
                abs_path=real_target,
                filename=filename,
                size=size or 0,
                mtime=mtime or 0.0,
                display_path=display_path,
                breadcrumbs=breadcrumbs,
                parent_href=parent_href,
                raw_href=file_href,
                previewable=_is_previewable_file(filename, size or 0),
            )

        current_href = base_href + "".join(f"{_quote_seg(s)}/" for s in sub_segments)
        parent_href = (
            base_href + "".join(f"{_quote_seg(s)}/" for s in sub_segments[:-1])
            if sub_segments
            else parent_of_base
        )
        display_path = base_display + "".join(f"{s}/" for s in sub_segments)

        dir_entries = []
        file_entries = []
        for entry_name in os.listdir(real_target):
            if entry_name in _IGNORED_INTERNAL_FILES or entry_name.endswith(".lock"):
                continue
            full_path = os.path.join(real_target, entry_name)
            try:
                _ensure_within_base(base_dir, full_path)
            except ForbiddenException:
                continue
            if os.path.isdir(full_path):
                dir_entries.append(
                    BrowseEntry(
                        name=f"{entry_name}/",
                        href=f"{current_href}{_quote_seg(entry_name)}/",
                        is_dir=True,
                        size=None,
                        mtime=_safe_mtime(full_path),
                    )
                )
            elif os.path.isfile(full_path):
                size, mtime = _safe_stat(full_path)
                raw_href = f"{current_href}{_quote_seg(entry_name)}"
                previewable = _is_previewable_file(entry_name, size or 0)
                file_entries.append(
                    BrowseEntry(
                        name=entry_name,
                        href=f"{raw_href}?view=1" if previewable else raw_href,
                        is_dir=False,
                        size=size,
                        mtime=mtime,
                        previewable=previewable,
                        raw_href=raw_href,
                    )
                )

        dir_entries.sort(key=lambda e: e.name.lower())
        file_entries.sort(key=lambda e: e.name.lower())

        entries = dir_entries + file_entries
        if not sub_segments and extra_root_entries:
            entries = list(extra_root_entries) + entries

        return DirectoryListing(
            display_path=display_path,
            breadcrumbs=breadcrumbs,
            parent_href=parent_href,
            entries=entries,
        )

    def _resolve_within_revision(
        self,
        ref: RecipeReference,
        rest: List[str],
        auth_user: Optional[str],
        rev_href: str,
        rev_display: str,
        rev_breadcrumbs: List[Breadcrumb],
        parent_href: str,
        show_revisions_link: bool = False,
        total_revs: int = 1,
    ) -> Union[DirectoryListing, FileResource]:
        if not rest:
            return self._list_revision_root(
                ref=ref,
                auth_user=auth_user,
                rev_href=rev_href,
                rev_display=rev_display,
                rev_breadcrumbs=rev_breadcrumbs,
                parent_href=parent_href,
                show_revisions_link=show_revisions_link,
                total_revs=total_revs,
            )

        section = rest[0]
        if section == SERVER_EXPORT_FOLDER:
            self._authorizer.check_read_conan(auth_user, ref)
            export_href = f"{rev_href}{SERVER_EXPORT_FOLDER}/"
            export_breadcrumbs = list(rev_breadcrumbs) + [
                Breadcrumb(label=SERVER_EXPORT_FOLDER, href=export_href),
            ]
            return self._browse_fs_tree(
                base_dir=self._server_store.export(ref),
                sub_segments=rest[1:],
                base_href=export_href,
                base_display=f"{rev_display}{SERVER_EXPORT_FOLDER}/",
                base_breadcrumbs=export_breadcrumbs,
                parent_of_base=rev_href,
            )

        if section == SERVER_PACKAGES_FOLDER:
            if len(rest) == 1:
                return self._list_package_ids(
                    ref=ref,
                    auth_user=auth_user,
                    rev_href=rev_href,
                    rev_display=rev_display,
                    rev_breadcrumbs=rev_breadcrumbs,
                )

            pkg_candidate = rest[1]
            _check_component(pkg_candidate)
            self._authorizer.check_read_conan(auth_user, ref)

            packages_dir = self._server_store.packages(ref)
            if not os.path.isdir(packages_dir):
                raise NotFoundException("Packages folder not found")

            valid_pkg_ids = sorted(list_folder_subdirs(packages_dir, level=1))
            package_id = _resolve_id_prefix(pkg_candidate, valid_pkg_ids)
            if not package_id:
                raise PackageNotFoundException(PkgReference(ref, pkg_candidate))

            pkgs_href = f"{rev_href}{SERVER_PACKAGES_FOLDER}/"
            pkg_id_href = f"{pkgs_href}{_quote_seg(pkg_candidate)}/"
            pkg_id_display = f"{rev_display}{SERVER_PACKAGES_FOLDER}/{pkg_candidate}/"
            pkg_id_breadcrumbs = list(rev_breadcrumbs) + [
                Breadcrumb(label=SERVER_PACKAGES_FOLDER, href=pkgs_href),
                Breadcrumb(label=pkg_candidate, href=pkg_id_href),
            ]

            pkg_rest = rest[2:]
            prevs = self._get_package_revisions_ordered(ref, package_id)
            if not prevs:
                raise PackageNotFoundException(PkgReference(ref, package_id))

            if pkg_rest and pkg_rest[0] == REVISIONS_SEGMENT:
                if len(pkg_rest) == 1:
                    return self._list_package_revisions(
                        ref=ref,
                        package_id=package_id,
                        auth_user=auth_user,
                        pkg_id_href=pkg_id_href,
                        pkg_id_display=pkg_id_display,
                        pkg_id_breadcrumbs=pkg_id_breadcrumbs,
                    )
                prev_candidate = pkg_rest[1]
                _check_component(prev_candidate)
                prev_id = _resolve_id_prefix(prev_candidate, [p[0] for p in prevs])
                if not prev_id:
                    raise PackageNotFoundException(PkgReference(ref, package_id, prev_candidate))
                pref = PkgReference(ref, package_id, prev_id)
                self._authorizer.check_read_package(auth_user, pref)

                revs_href = f"{pkg_id_href}{REVISIONS_SEGMENT}/"
                prev_href = f"{revs_href}{_quote_seg(prev_candidate)}/"
                prev_breadcrumbs = list(pkg_id_breadcrumbs) + [
                    Breadcrumb(label=REVISIONS_SEGMENT, href=revs_href),
                    Breadcrumb(label=prev_candidate, href=prev_href),
                ]
                return self._browse_fs_tree(
                    base_dir=self._server_store.package(pref),
                    sub_segments=pkg_rest[2:],
                    base_href=prev_href,
                    base_display=f"{pkg_id_display}{REVISIONS_SEGMENT}/{prev_candidate}/",
                    base_breadcrumbs=prev_breadcrumbs,
                    parent_of_base=revs_href,
                )

            # Default: serve directly from latest package revision
            latest_prev = prevs[0][0]
            latest_pref = PkgReference(ref, package_id, latest_prev)
            self._authorizer.check_read_package(auth_user, latest_pref)

            # Backwards compatibility: if first segment matches a known PREV ID (legacy full URL)
            # and is not a file/folder in latest PREV, resolve that PREV directly.
            if pkg_rest:
                latest_dir = self._server_store.package(latest_pref)
                candidate_first = pkg_rest[0]
                if not os.path.exists(os.path.join(latest_dir, candidate_first)):
                    matched_prev = _resolve_id_prefix(candidate_first, [p[0] for p in prevs])
                    if matched_prev:
                        explicit_pref = PkgReference(ref, package_id, matched_prev)
                        self._authorizer.check_read_package(auth_user, explicit_pref)
                        explicit_href = f"{pkg_id_href}{_quote_seg(candidate_first)}/"
                        explicit_breadcrumbs = list(pkg_id_breadcrumbs) + [
                            Breadcrumb(label=candidate_first, href=explicit_href),
                        ]
                        return self._browse_fs_tree(
                            base_dir=self._server_store.package(explicit_pref),
                            sub_segments=pkg_rest[1:],
                            base_href=explicit_href,
                            base_display=f"{pkg_id_display}{candidate_first}/",
                            base_breadcrumbs=explicit_breadcrumbs,
                            parent_of_base=pkg_id_href,
                        )

            extra_entries = None
            if len(prevs) > 1:
                extra_entries = [
                    BrowseEntry(
                        name=f"{REVISIONS_SEGMENT}/",
                        href=f"{pkg_id_href}{REVISIONS_SEGMENT}/",
                        is_dir=True,
                        size=None,
                        mtime=prevs[0][1],
                        note=f"{len(prevs)} revisions",
                    )
                ]

            return self._browse_fs_tree(
                base_dir=self._server_store.package(latest_pref),
                sub_segments=pkg_rest,
                base_href=pkg_id_href,
                base_display=pkg_id_display,
                base_breadcrumbs=pkg_id_breadcrumbs,
                parent_of_base=pkgs_href,
                extra_root_entries=extra_entries,
            )

        raise NotFoundException("Path not found")

    def resolve(
        self, segments: List[str], auth_user: Optional[str], prefix: str = ""
    ) -> Union[DirectoryListing, FileResource]:
        """Resolve a parsed /browse/<segments> path into a DirectoryListing or FileResource."""
        if not segments:
            return self.list_packages(auth_user, prefix=prefix)

        name = segments[0]
        _check_component(name)
        if len(segments) == 1:
            return self.list_references(name, auth_user, prefix=prefix)

        version = segments[1]
        _check_component(version)

        if len(segments) >= 3 and segments[2].startswith("@"):
            if len(segments) < 4:
                raise NotFoundException("Invalid reference path")
            user = segments[2][1:]
            channel = segments[3]
            if not user:
                raise ForbiddenException("Invalid user in reference path")
            _check_component(user)
            _check_component(channel)
            ref_prefix_len = 4
        else:
            user = None
            channel = None
            ref_prefix_len = 2

        rest = segments[ref_prefix_len:]
        ref_norev = RecipeReference(name, version, user, channel, revision=None)
        self._authorizer.check_read_conan(auth_user, ref_norev)

        revs = self._get_recipe_revisions_ordered(ref_norev)
        if not revs:
            raise RecipeNotFoundException(ref_norev)

        ref_href = _ref_base_href(ref_norev, prefix)
        ref_display = f"/{name}/{_ref_display(ref_norev)}/"
        ref_breadcrumbs = self._recipe_breadcrumbs(ref_norev, prefix)
        parent_name_href = f"{prefix}/browse/{_quote_seg(name)}/"

        # Explicit recipe revision history: /browse/<ref>/_revisions/[<rrev>/...]
        if rest and rest[0] == REVISIONS_SEGMENT:
            if len(rest) == 1:
                return self._list_recipe_revisions(ref_norev, auth_user, prefix=prefix)
            rrev_candidate = rest[1]
            _check_component(rrev_candidate)
            rrev_id = _resolve_id_prefix(rrev_candidate, [r[0] for r in revs])
            if not rrev_id:
                raise RecipeNotFoundException(
                    RecipeReference(name, version, user, channel, revision=rrev_candidate)
                )
            ref = RecipeReference(name, version, user, channel, revision=rrev_id)
            revs_href = f"{ref_href}{REVISIONS_SEGMENT}/"
            rrev_href = f"{revs_href}{_quote_seg(rrev_candidate)}/"
            rrev_breadcrumbs = list(ref_breadcrumbs) + [
                Breadcrumb(label=REVISIONS_SEGMENT, href=revs_href),
                Breadcrumb(label=rrev_candidate, href=rrev_href),
            ]
            return self._resolve_within_revision(
                ref=ref,
                rest=rest[2:],
                auth_user=auth_user,
                rev_href=rrev_href,
                rev_display=f"{ref_display}{REVISIONS_SEGMENT}/{rrev_candidate}/",
                rev_breadcrumbs=rrev_breadcrumbs,
                parent_href=revs_href,
            )

        # Short default path: /browse/<ref>/[export/... | package/...] -> latest RREV directly
        if not rest or rest[0] in (SERVER_EXPORT_FOLDER, SERVER_PACKAGES_FOLDER):
            latest_rrev = revs[0][0]
            latest_ref = RecipeReference(name, version, user, channel, revision=latest_rrev)
            return self._resolve_within_revision(
                ref=latest_ref,
                rest=rest,
                auth_user=auth_user,
                rev_href=ref_href,
                rev_display=ref_display,
                rev_breadcrumbs=ref_breadcrumbs,
                parent_href=parent_name_href,
                show_revisions_link=True,
                total_revs=len(revs),
            )

        # Backwards compatibility: direct /browse/<ref>/<rrev>/... URLs
        rrev_candidate = rest[0]
        _check_component(rrev_candidate)
        rrev_id = _resolve_id_prefix(rrev_candidate, [r[0] for r in revs])
        if not rrev_id:
            raise NotFoundException("Path not found")
        explicit_ref = RecipeReference(name, version, user, channel, revision=rrev_id)
        explicit_href = f"{ref_href}{_quote_seg(rrev_candidate)}/"
        explicit_breadcrumbs = list(ref_breadcrumbs) + [
            Breadcrumb(label=rrev_candidate, href=explicit_href),
        ]
        return self._resolve_within_revision(
            ref=explicit_ref,
            rest=rest[1:],
            auth_user=auth_user,
            rev_href=explicit_href,
            rev_display=f"{ref_display}{rrev_candidate}/",
            rev_breadcrumbs=explicit_breadcrumbs,
            parent_href=ref_href,
        )
