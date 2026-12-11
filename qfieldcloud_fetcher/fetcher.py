#!/usr/bin/env python3
import argparse
import hashlib
import json
import os
import shutil
import stat
import sys
import time
from collections import Counter
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Dict, Optional, Tuple

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from dotenv import load_dotenv
from qfieldcloud_sdk import sdk  # type: ignore[import-untyped]

from qfieldcloud_fetcher.fs_utils import nearest_existing_parent, require_directory_access, require_replaceable_tree

PLAIN_MD5_HEX_LEN = 32


# ---------------------------
# CLI & state
# ---------------------------
def parse_args():
    p = argparse.ArgumentParser(
        description="Fetch QFieldCloud projects. In incremental mode, if any GPKG changes in a project, re-download the whole project. Starts with a clean per-project dir."
    )
    p.add_argument(
        "--mode",
        choices=["incremental", "all"],
        default="incremental",
        help="Download mode: 'incremental' (default) or 'all'.",
    )
    p.add_argument(
        "--state-file",
        default=None,
        help="Path to JSON state file (defaults to DATA_PATH/state.json).",
    )
    p.add_argument(
        "--summary-file",
        help="Also write this run's fetch summary to this path.",
    )
    p.add_argument(
        "--project",
        default=None,
        help="Restrict download to a single project by *name* (overrides mode/state).",
    )
    p.add_argument(
        "--interactive",
        action="store_true",
        help="Preview and choose next action from a menu (never used in cron).",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be done without downloading or deleting anything.",
    )
    p.add_argument(
        "--manifest-file",
        default=None,
        help="Path to queued deletes manifest (defaults to DATA_PATH/pending_remote_deletes.json).",
    )
    p.add_argument(
        "--clean-pictures",
        action="store_true",
        help="Also wipe local pictures for selected projects before fetching.",
    )
    return p.parse_args()


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def load_state(path: str) -> Dict[str, Any]:
    if not path or not os.path.exists(path):
        return {"last_pull": None, "files": {}}
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_state(state: Dict[str, Any], path: str) -> None:
    if not path:
        return
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, sort_keys=True)
    os.replace(tmp, path)


def atomic_write_text(path: str, content: str) -> None:
    directory = Path(path).parent
    directory.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=directory) as staging:
        staged_file = Path(staging) / "content"
        staged_file.write_text(content, encoding="utf-8")
        os.replace(staged_file, path)


# ---------------------------
# HTTP session & downloader
# ---------------------------
def make_session() -> requests.Session:
    s = requests.Session()
    retry = Retry(
        total=6,
        connect=6,
        read=6,
        backoff_factor=1.2,
        status_forcelist=(502, 503, 504, 522, 524),
        allowed_methods=frozenset(["GET"]),
        raise_on_status=False,
        respect_retry_after_header=True,
    )
    adapter = HTTPAdapter(max_retries=retry, pool_connections=10, pool_maxsize=20)
    s.mount("https://", adapter)
    s.mount("http://", adapter)
    return s


SESSION = make_session()


def file_md5(path: str, chunk_size: int = 4 * 1024 * 1024) -> str:
    h = hashlib.md5()
    with open(path, "rb") as f:
        while True:
            b = f.read(chunk_size)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def is_plain_md5(value: Optional[str]) -> bool:
    if not value or len(value) != PLAIN_MD5_HEX_LEN:
        return False
    return all(c in "0123456789abcdefABCDEF" for c in value)


def download_with_retries(
    url: str,
    dest_path: str,
    auth_header: str,
    expected_md5: Optional[str],
    expected_size: Optional[int] = None,
    max_attempts: int = 6,
) -> bool:
    """
    Robust, resumable downloader:
    - Writes to dest_path+'.part'
    - Attempts resume with Range if partial exists
    - Retries on network/stream errors
    - Verifies size at the end (if provided)
    - Verifies MD5 at the end only when the server provides a plain MD5
    """
    headers_base = {"Authorization": auth_header, "Accept": "*/*"}
    tmp_path = dest_path + ".part"

    for attempt in range(1, max_attempts + 1):
        try:
            try:
                partial = os.lstat(tmp_path)
            except FileNotFoundError:
                resume_from = 0
            else:
                if not stat.S_ISREG(partial.st_mode) or partial.st_nlink != 1:
                    raise SystemExit(f"Unsafe partial download file {tmp_path!r}")
                resume_from = partial.st_size
            tried_fresh = False

            while True:
                headers = dict(headers_base)
                if resume_from > 0:
                    headers["Range"] = f"bytes={resume_from}-"

                safe_url = requests.utils.requote_uri(url)
                with SESSION.get(safe_url, headers=headers, stream=True, timeout=(15, 120)) as r:
                    if resume_from > 0 and r.status_code == 200:
                        r.close()
                        with suppress(Exception):
                            os.remove(tmp_path)
                        resume_from = 0
                        if tried_fresh:
                            raise IOError("Server ignored Range resume twice")
                        tried_fresh = True
                        continue

                    if r.status_code not in (200, 206):
                        if r.status_code in (502, 503, 504, 522, 524):
                            raise IOError(f"Transient HTTP {r.status_code} for {url}")
                        raise IOError(f"HTTP {r.status_code} for {url}")

                    mode = "ab" if (resume_from > 0 and r.status_code == 206) else "wb"
                    with open(tmp_path, mode) as f:
                        for chunk in r.iter_content(chunk_size=1024 * 1024):
                            if chunk:
                                f.write(chunk)
                # ✅ finished streaming this attempt
                break

            if expected_size is not None:
                local_size = os.path.getsize(tmp_path)
                if local_size != expected_size:
                    raise IOError(f"Size mismatch: got {local_size}, expected {expected_size}")

            if is_plain_md5(expected_md5):
                local_md5 = file_md5(tmp_path).lower()
                if local_md5 != expected_md5.lower():
                    raise IOError(f"MD5 mismatch: got {local_md5}, expected {expected_md5}")

            os.replace(tmp_path, dest_path)
            print(f"Downloaded {url}")
            return True

        except (
            requests.exceptions.ChunkedEncodingError,
            requests.exceptions.ReadTimeout,
            requests.exceptions.ConnectTimeout,
            requests.exceptions.ConnectionError,
            IOError,
        ) as e:
            if attempt >= max_attempts:
                print(f"ERROR: {e} (giving up) for {url}")
                with suppress(Exception):
                    os.remove(tmp_path)
                return False
            sleep = min(30, 1.2**attempt)
            print(f"Warn: {e} — retry {attempt}/{max_attempts} in {sleep:.1f}s for {url}")
            time.sleep(sleep)
    return False


# ---------------------------
# QFieldCloud helpers
# ---------------------------
def extract_md5_and_version(file_entry: dict) -> Tuple[Optional[str], Optional[str]]:
    """
    Prefer MD5/version_id from the 'versions' list where is_latest == true.
    Fallback to top-level md5sum/version_id if versions are absent.
    """
    versions = file_entry.get("versions") or []
    latest = next((v for v in versions if v.get("is_latest")), None)
    if latest:
        return latest.get("md5sum"), latest.get("version_id")
    return file_entry.get("md5sum"), file_entry.get("version_id")


def url_project_id(file_url: str) -> Optional[str]:
    try:
        parts = file_url.split("/api/v1/files/", 1)[1].split("/", 1)
        return parts[0]
    except Exception:
        return None


def jpg_layer_and_file_name(file_name_or_url: str) -> Tuple[str, str]:
    if "/DCIM/" in file_name_or_url:
        after_dcim = file_name_or_url.split("/DCIM/", 1)[1]
    elif file_name_or_url.startswith("DCIM/"):
        after_dcim = file_name_or_url.split("DCIM/", 1)[1]
    else:
        return "unknown", os.path.basename(file_name_or_url)

    if "/" not in after_dcim:
        return "unknown", after_dcim

    layer_name, file_name = after_dcim.split("/", 1)
    return layer_name or "unknown", file_name


def count_jpgs(by_layer: Dict[str, list[str]]) -> int:
    return sum(len(v) for v in by_layer.values())


def build_preview(
    proj_id_to_name: Dict[str, str],
    gpkg_urls_by_project: Dict[str, list[str]],
    gpkg_md5_by_url: Dict[str, str],
    jpg_urls_by_project: Dict[str, Dict[str, list[str]]],
    prev_gpkg_by_project: Dict[str, Dict[str, str]],
) -> Dict[str, Dict[str, Any]]:
    """
    Returns per-project info:
    - name
    - num_gpkg, num_jpg
    - changed (bool) based on GPKG md5 vs state
    - changed_gpkgs (list of filenames)
    - reason ('changed', 'new', 'unchanged')
    """
    preview: Dict[str, Dict[str, Any]] = {}
    for pid, urls in gpkg_urls_by_project.items():
        prev = prev_gpkg_by_project.get(pid, {})
        current = {u: gpkg_md5_by_url.get(u, "") for u in urls}
        changed = False
        changed_list: list[str] = []

        if set(current.keys()) != set(prev.keys()):
            changed = True
            changed_list = [os.path.basename(u) for u in set(current.keys()).symmetric_difference(prev.keys())]
        else:
            for u, md5 in current.items():
                if not md5 or prev.get(u, "") != md5:
                    changed = True
                    changed_list.append(os.path.basename(u))

        reason = "changed" if changed else ("new" if not prev else "unchanged")
        preview[pid] = {
            "name": proj_id_to_name[pid],
            "num_gpkg": len(urls),
            "num_jpg": count_jpgs(jpg_urls_by_project.get(pid, {})),
            "changed": changed,
            "changed_gpkgs": sorted(changed_list),
            "reason": reason,
        }
    return preview


def print_preview(preview: Dict[str, Dict[str, Any]], last_pull: Optional[str]) -> None:
    if last_pull:
        print(f"Last pull (state): {last_pull}")
    print("Projects overview:")
    rows = sorted(preview.values(), key=lambda x: x["name"].lower())
    for i, info in enumerate(rows, 1):
        mark = "★" if info["changed"] else " "
        cg = f" [{', '.join(info['changed_gpkgs'])}]" if info["changed_gpkgs"] else ""
        print(
            f"{i:2d}. {mark} {info['name']:<30} "
            f"GPKG: {info['num_gpkg']:>3}  JPG: {info['num_jpg']:>4}  status: {info['reason']}{cg}"
        )
    print("Legend: ★ = changed (based on GPKG MD5 vs state)")


# ---------------------------
# Manifest helpers (queue only; no deletion here)
# ---------------------------
def manifest_path_for(args, data_path: str) -> str:
    return args.manifest_file or os.path.join(data_path, "pending_remote_deletes.json")


def load_manifest(path: str) -> list[dict]:
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_manifest(entries: list[dict], path: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(entries, f, indent=2, sort_keys=True)
    os.replace(tmp, path)


def append_manifest(path: str, entry: dict) -> None:
    entries = load_manifest(path)
    keep: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for e in entries + [entry]:
        k = (str(e.get("project_id")), str(e.get("remote_name")))
        if k in seen:
            continue
        seen.add(k)
        keep.append(e)
    save_manifest(keep, path)


# ---------------------------
# Main logic
# ---------------------------
def main():
    args = parse_args()

    load_dotenv()
    instance = os.getenv("QFIELDCLOUD_INSTANCE")
    username = os.getenv("QFIELDCLOUD_USERNAME")
    password = os.getenv("QFIELDCLOUD_PASSWORD")
    data_path = os.getenv("DATA_PATH")

    if not all([instance, username, password, data_path]):
        raise SystemExit("Missing env vars: QFIELDCLOUD_INSTANCE, QFIELDCLOUD_USERNAME, QFIELDCLOUD_PASSWORD, DATA_PATH")

    api_base = f"{instance}/api/v1/"
    files_base = f"{instance}/api/v1/files/"
    in_gpkg_path = os.path.join(data_path, "in", "gpkg")
    in_jpg_path = os.path.join(data_path, "in", "pictures")

    # ✳️ marker & summary
    marker_path = os.path.join(data_path, ".qfc_changed")
    summary_path = os.path.join(data_path, "last_fetch_summary.json")

    def write_summary(
        projects_selected: list[str] | None = None,
        *,
        had_changes: bool = False,
        downloaded_files: int = 0,
        manifest: str | None = None,
    ) -> None:
        summary = {
            "mode": args.mode,
            "had_changes": had_changes,
            "projects_selected": projects_selected or [],
            "downloaded_files": downloaded_files,
        }
        if manifest is not None:
            summary["manifest"] = manifest
        content = json.dumps(summary, indent=2)
        atomic_write_text(summary_path, content)
        if args.summary_file and os.path.abspath(args.summary_file) != os.path.abspath(summary_path):
            atomic_write_text(args.summary_file, content)

        if had_changes:
            atomic_write_text(marker_path, "changed\n")
        elif not args.dry_run:
            with suppress(FileNotFoundError):
                os.remove(marker_path)

    state_path = args.state_file or os.path.join(data_path, "state.json")
    state = load_state(state_path)
    state_files: Dict[str, Dict[str, Any]] = state.get("files", {})

    # Connect
    client = sdk.Client(url=f"{api_base}")
    credentials = client.login(username=username, password=password)
    auth_token = credentials.get("token")
    if not auth_token:
        raise SystemExit("Error: Could not authenticate with the server")
    auth_header = f"Token {auth_token}"

    projects = client.list_projects()
    proj_id_to_name = {p["id"]: p["name"] for p in projects}

    # Build maps
    gpkg_urls_by_project: Dict[str, list[str]] = {}
    gpkg_md5_by_url: Dict[str, str] = {}
    jpg_urls_by_project: Dict[str, Dict[str, list[str]]] = {}
    meta_by_url: Dict[str, Dict[str, Any]] = {}

    for project in projects:
        proj_id = project["id"]
        project_files = client.list_remote_files(project_id=proj_id)

        gpkg_urls: list[str] = []
        for f in project_files:
            fname = f.get("name", "")
            if fname.endswith(".gpkg") and "map" not in fname:
                file_url = f"{files_base}{proj_id}/{fname}"
                md5, vid = extract_md5_and_version(f)
                if md5:
                    gpkg_md5_by_url[file_url] = md5
                gpkg_urls.append(file_url)
                meta_by_url[file_url] = {"md5": md5, "version_id": vid, "size": f.get("size"), "name": fname}
        gpkg_urls_by_project[proj_id] = gpkg_urls

        by_layer: Dict[str, list[str]] = {}
        for f in project_files:
            fname = f.get("name", "")
            if fname.lower().endswith(".jpg"):
                file_url = f"{files_base}{proj_id}/{fname}"
                layer_name, _file_name = jpg_layer_and_file_name(fname)
                by_layer.setdefault(layer_name, []).append(file_url)
                md5, vid = extract_md5_and_version(f)
                meta_by_url[file_url] = {"md5": md5, "version_id": vid, "size": f.get("size"), "name": fname}
        jpg_urls_by_project[proj_id] = by_layer

    # Detect previous md5 snapshot per project (GPKGs only)
    prev_gpkg_by_project: Dict[str, Dict[str, str]] = {}
    for url, info in state_files.items():
        if not url.endswith(".gpkg"):
            continue
        pid = url_project_id(url)
        if not pid:
            continue
        prev_gpkg_by_project.setdefault(pid, {})[url] = (info.get("md5") or "")

    # Build preview (name, counts, changed flags)
    preview = build_preview(
        proj_id_to_name,
        gpkg_urls_by_project,
        gpkg_md5_by_url,
        jpg_urls_by_project,
        prev_gpkg_by_project,
    )

    # Show preview always (useful in logs)
    print_preview(preview, state.get("last_pull"))

    def select_exact(name: str) -> list[str]:
        matches = [project_id for project_id, project_name in proj_id_to_name.items() if project_name == name]
        if not matches:
            raise SystemExit(f"Error: No project found with name {name!r}")
        return matches

    # Compute default selection (non-interactive path)
    def default_selection() -> list[str]:
        if args.project is not None:
            return select_exact(args.project)
        if args.mode == "all" or not state_files:
            return list(gpkg_urls_by_project.keys())
        return [pid for pid, info in preview.items() if info["changed"]]

    projects_to_fetch: list[str]

    if args.interactive:
        print("\nChoose next action:")
        print("  [A] Update all 'changed' projects")
        print("  [L] Update ALL projects (ignore state)")
        print("  [S] Select projects by number (comma separated)")
        print("  [P] Update a project by exact name")
        print("  [N] Do nothing and exit")
        choice = input("> ").strip().lower()

        if choice == "n":
            print("No action selected. Exiting.")
            write_summary()
            return

        elif choice == "l":
            projects_to_fetch = list(gpkg_urls_by_project.keys())

        elif choice == "a":
            projects_to_fetch = [pid for pid, info in preview.items() if info["changed"]]
            if not projects_to_fetch:
                print("No changed projects. Nothing to do.")
                write_summary()
                return

        elif choice == "s":
            rows = sorted(((info["name"], pid) for pid, info in preview.items()), key=lambda x: x[0].lower())
            idx_map = {i + 1: pid for i, (_, pid) in enumerate(rows)}
            sel = input("Enter numbers (e.g. 1,3,5): ").strip()
            picks: list[str] = []
            if sel:
                for token in sel.replace(" ", "").split(","):
                    if token.isdigit() and (pid := idx_map.get(int(token))):
                        picks.append(pid)
            projects_to_fetch = list(dict.fromkeys(picks))
            if not projects_to_fetch:
                print("No valid selection. Exiting.")
                write_summary()
                return

        elif choice == "p":
            projects_to_fetch = select_exact(input("Exact project name: "))

        else:
            print("Unrecognized choice. Exiting.")
            write_summary()
            return
    else:
        projects_to_fetch = default_selection()

    def validate_directory(parent: Path, name: str, name_limit: int, purpose: str, *, retained: bool = True) -> None:
        if (
            not name.strip()
            or name in {".", ".."}
            or "/" in name
            or "\\" in name
            or not name.isprintable()
            or 0 < name_limit < len(os.fsencode(name))
        ):
            raise SystemExit(f"Invalid {purpose} directory name {name!r}")
        directory = parent / name
        if retained and directory.is_symlink():
            raise SystemExit(f"The {purpose} directory {directory} is a symbolic link")
        if retained and directory.exists() and not directory.is_dir():
            raise SystemExit(f"The {purpose} path {directory} is not a directory")

    name_counts = Counter(proj_id_to_name.values())
    package_root = Path(in_gpkg_path)
    picture_root = Path(in_jpg_path)
    package_name_limit = os.pathconf(nearest_existing_parent(package_root), "PC_NAME_MAX")
    picture_name_limit = os.pathconf(nearest_existing_parent(picture_root), "PC_NAME_MAX")
    for project_id in projects_to_fetch:
        name = proj_id_to_name[project_id]
        if name_counts[name] > 1:
            raise SystemExit(f"Ambiguous project name {name!r} belongs to multiple cloud projects")
        validate_directory(package_root, name, package_name_limit, "project")
        validate_directory(picture_root, name, picture_name_limit, "project")
        for layer_name in jpg_urls_by_project[project_id]:
            validate_directory(
                picture_root / name, layer_name, picture_name_limit, "photo layer", retained=not args.clean_pictures
            )

    # Show the plan that will be executed
    if projects_to_fetch:
        print("\nPlan:")
        for pid in projects_to_fetch:
            info = preview[pid]
            tag = "(changed)" if info["changed"] else "(forced)"
            print(f" - {info['name']} {tag}: GPKG={info['num_gpkg']}, JPG={info['num_jpg']}")
    else:
        print("\nPlan: nothing to do.")

    if args.dry_run:
        print("\n--dry-run: exiting before any download.")
        write_summary([preview[pid]["name"] for pid in projects_to_fetch])
        return

    if not projects_to_fetch:
        print("No project selected/changed. Nothing to fetch.")
        state["last_pull"] = utcnow_iso()
        save_state(state, state_path)
        write_summary()
        return

    # Replacing a project invalidates its saved checksums even if the fetch is interrupted.
    previous_count = len(state_files)
    for project_id in projects_to_fetch:
        for previous_url in prev_gpkg_by_project.get(project_id, {}):
            del state_files[previous_url]
    if len(state_files) != previous_count:
        save_state(state, state_path)

    # Prepare base dirs (do not wipe pictures root by default)
    os.makedirs(in_gpkg_path, exist_ok=True)
    os.makedirs(in_jpg_path, exist_ok=True)

    # Clean only the selected projects' subdirs
    for pid in projects_to_fetch:
        pname = proj_id_to_name[pid]
        gpkg_dir = os.path.join(in_gpkg_path, pname)
        require_replaceable_tree(
            Path(gpkg_dir),
            f"replace local GPKG directory for project '{pname}'",
        )
        with suppress(FileNotFoundError):
            shutil.rmtree(gpkg_dir)
        os.makedirs(gpkg_dir, exist_ok=True)

        jpg_dir = os.path.join(in_jpg_path, pname)
        if args.clean_pictures:
            require_replaceable_tree(
                Path(jpg_dir),
                f"replace local picture directory for project '{pname}'",
            )
            with suppress(FileNotFoundError):
                shutil.rmtree(jpg_dir)
        else:
            require_directory_access(
                Path(jpg_dir),
                f"prepare local picture directory for project '{pname}'",
            )
        os.makedirs(jpg_dir, exist_ok=True)

    print("Projects to fetch:", ", ".join(f"{proj_id_to_name[pid]}({pid})" for pid in projects_to_fetch))

    # Download selected projects fully
    all_ok = True
    downloaded_files = 0
    manifest = manifest_path_for(args, data_path)

    for pid in projects_to_fetch:
        pname = proj_id_to_name[pid]
        gpkg_dir = os.path.join(in_gpkg_path, pname)
        jpg_base = os.path.join(in_jpg_path, pname)

        # GPKGs
        for file_url in gpkg_urls_by_project.get(pid, []):
            filename = os.path.basename(file_url)
            dest = os.path.join(gpkg_dir, filename)
            remote_md5 = gpkg_md5_by_url.get(file_url)
            remote_size = meta_by_url.get(file_url, {}).get("size")
            ok = download_with_retries(file_url, dest, auth_header, remote_md5, remote_size)
            if ok:
                downloaded_files += 1
                state_files[file_url] = {"md5": (remote_md5 or file_md5(dest)), "downloaded_at": utcnow_iso()}
            else:
                all_ok = False

        # Prepare layer subdirs by GPKG stems
        stems = [os.path.splitext(os.path.basename(u))[0] for u in gpkg_urls_by_project.get(pid, [])]
        layer_dirs = {s: os.path.join(jpg_base, s) for s in stems}
        for d in layer_dirs.values():
            os.makedirs(d, exist_ok=True)

        # JPGs (download all) — queue remote delete for finalizer (no deletion here)
        for layer_name, urls in jpg_urls_by_project.get(pid, {}).items():
            save_dir = layer_dirs.get(layer_name) or os.path.join(jpg_base, layer_name)
            os.makedirs(save_dir, exist_ok=True)
            for file_url in urls:
                _remote_layer_name, file_name = jpg_layer_and_file_name(file_url)
                dest = os.path.join(save_dir, file_name.replace("/", "_"))

                meta = meta_by_url.get(file_url, {})
                remote_md5 = meta.get("md5")
                remote_size = meta.get("size")
                ok = download_with_retries(file_url, dest, auth_header, remote_md5, remote_size)
                if ok:
                    downloaded_files += 1
                    name_in_project = meta.get("name") or os.path.join("DCIM", layer_name, file_name)
                    append_manifest(
                        manifest,
                        {
                            "project_id": pid,
                            "project_name": pname,
                            "remote_name": name_in_project,
                            "remote_md5": remote_md5,
                            "local_path": dest,
                            "queued_at": utcnow_iso(),
                        },
                    )
                else:
                    all_ok = False

    if all_ok:
        state["files"] = state_files
        state["last_pull"] = utcnow_iso()
        save_state(state, state_path)

    selected_names = [proj_id_to_name[project_id] for project_id in projects_to_fetch]
    write_summary(selected_names, had_changes=all_ok, downloaded_files=downloaded_files, manifest=manifest)

    if not all_ok:
        print("Some downloads failed — not triggering downstream pipeline.")
        sys.exit(1)

    print(f"Done. Mode={args.mode}. Refreshed projects: {', '.join(selected_names)}")
    print(f"Summary: {args.summary_file or summary_path}  Marker: {marker_path}")
    print(f"Queued remote deletions manifest: {manifest} (final cleanup happens in pictures_finalize.py)")

if __name__ == "__main__":
    main()
