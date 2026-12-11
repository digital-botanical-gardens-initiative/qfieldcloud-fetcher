#!/usr/bin/env python3
import argparse
import os, json
from pathlib import Path
from datetime import datetime
from dotenv import load_dotenv
from qfieldcloud_sdk import sdk  # type: ignore[import-untyped]

def load_json(path, default):
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return json.load(f)
    except FileNotFoundError:
        return default

def save_json_atomic(obj, path):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(obj, f, indent=2, sort_keys=True)
    tmp.replace(p)

def path_is_under(path: Path, root: Path) -> bool:
    try:
        path.resolve(strict=False).relative_to(root.resolve(strict=False))
        return True
    except ValueError:
        return False

def final_picture_exists(processed_entry, nextcloud_root, project, layer):
    if not isinstance(processed_entry, dict):
        return False, None

    final_root = Path(nextcloud_root) / "pictures" / project / layer
    candidates = []
    final_path = processed_entry.get("final_path")
    if final_path:
        candidates.append(Path(final_path))

    final_name = processed_entry.get("final_name")
    if final_name:
        candidates.append(final_root / final_name)

    seen = set()
    for candidate in candidates:
        candidate_key = str(candidate)
        if candidate_key in seen:
            continue
        seen.add(candidate_key)

        if not path_is_under(candidate, final_root):
            continue
        try:
            if candidate.is_file():
                return True, candidate
        except PermissionError:
            continue

    return False, candidates[0] if candidates else None

def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Finalize remote deletes and raw cleanup.")
    parser.add_argument("--project", default=None, help="Only process a single project by name.")
    parser.add_argument("--interactive", action="store_true", help="Ask before deleting queued photos for the selected project.")
    parser.add_argument(
        "--enable-remote-delete",
        action="store_true",
        help="Actually delete processed pictures from QFieldCloud and remove their raw staged copies.",
    )
    parser.add_argument(
        "--force-remote-delete",
        action="store_true",
        help="Delete remote pictures even if processed_ok/raw checks are not satisfied. Implies --enable-remote-delete.",
    )
    parser.add_argument(
        "--keep-raw",
        action="store_true",
        help="Delete QFieldCloud remote pictures but leave staged raw copies in NextCloud.",
    )
    args = parser.parse_args()
    if args.interactive and (not args.project or args.force_remote_delete or args.enable_remote_delete):
        parser.error("--interactive requires --project and a fresh deletion decision")
    return args


def main():
    args = parse_args()
    if args.project:
        print(f"Filtering to project: {args.project}")

    load_dotenv()
    instance = os.getenv("QFIELDCLOUD_INSTANCE")
    username = os.getenv("QFIELDCLOUD_USERNAME")
    password = os.getenv("QFIELDCLOUD_PASSWORD")
    data_path = os.getenv("DATA_PATH")
    nextcloud_root = os.getenv("NEXTCLOUD_FOLDER")
    remote_delete_enabled = args.enable_remote_delete or args.force_remote_delete
    force_remote = args.force_remote_delete
    if not all([instance, username, password, data_path, nextcloud_root]):
        raise SystemExit("Missing env vars: QFIELDCLOUD_INSTANCE, QFIELDCLOUD_USERNAME, QFIELDCLOUD_PASSWORD, DATA_PATH, NEXTCLOUD_FOLDER")

    manifest_path = os.path.join(data_path, "pending_remote_deletes.json")
    processed_ok_path = os.path.join(data_path, "processed_ok.json")

    manifest = load_json(manifest_path, [])
    processed_ok = load_json(processed_ok_path, {})

    if args.interactive:
        pending = sum(entry.get("project_name") == args.project for entry in manifest)
        if not pending:
            print(f"No photos queued for {args.project}.")
            return
        raw_action = "Keep staged raw copies." if args.keep_raw else "Also remove their staged raw copies."
        try:
            answer = input(f"{args.project} has {pending} queued photos, including earlier runs. Delete eligible originals from QFieldCloud? {raw_action} [y/N] ")
        except EOFError:
            answer = ""
        remote_delete_enabled = answer.strip().lower() in {"y", "yes"}

    if not remote_delete_enabled:
        pending = 0
        for entry in manifest:
            if args.project and entry.get("project_name") != args.project:
                continue
            pending += 1
        print(
            "Remote cleanup disabled; leaving QFieldCloud photos and staged raw files untouched. "
            f"Pending manifest entries for this run scope: {pending}"
        )
        return

    client = sdk.Client(url=f"{instance}/api/v1/")
    token = client.login(username=username, password=password).get("token")
    if not token:
        raise SystemExit("Error: Could not authenticate with the server")

    keep = []
    deleted_remote = removed_raw = kept = skipped_other = 0

    for e in manifest:
        proj_id = e.get("project_id")
        proj_name = e.get("project_name")
        remote_name = e.get("remote_name")  # DCIM/layer/IMG_123.jpg
        if args.project and proj_name != args.project:
            keep.append(e); skipped_other += 1; continue
        # The SDK accepts glob patterns. A queued filename must identify one literal photo.
        if (not isinstance(remote_name, str) or not remote_name.startswith("DCIM/")
                or not remote_name.lower().endswith(".jpg") or any(character in remote_name for character in "*?[]\\")
                or any(part in {"", ".", ".."} for part in remote_name.split("/"))):
            print(f"Skipping unsafe remote photo name in {proj_name}.")
            keep.append(e)
            kept += 1
            continue

        relative = remote_name.removeprefix("DCIM/")
        layer, separator, original = relative.partition("/")
        if separator:
            original = original.replace("/", "_")
        else:
            layer, original = "unknown", relative

        # Conditions to allow cleanup:
        # 1) processed_ok says this original is fully processed
        key = f"{proj_name}/{layer}/{original}"
        processed_entry = processed_ok.get(key)
        is_processed = bool(processed_entry)

        # 2) final processed picture must be present in NEXTCLOUD_FOLDER/pictures
        final_exists, final_path = final_picture_exists(processed_entry, nextcloud_root, proj_name, layer)
        if not final_exists:
            print(
                f"Warning: final NextCloud picture missing for {remote_name}; "
                f"expected under {Path(nextcloud_root) / 'pictures'}"
                + (f" (candidate: {final_path})" if final_path else "")
                + ". Keeping remote/raw delete pending."
            )
            keep.append(e); kept += 1; continue

        # A regular staged file is required for normal cleanup.
        raw_path = Path(nextcloud_root) / "pictures_raw" / proj_name / layer / original
        try:
            raw_exists = raw_path.is_file()
        except PermissionError as ex:
            if force_remote:
                raw_exists = False
                print(f"Warning: cannot check raw copy for {remote_name}; continuing because force delete is enabled: {ex}")
            else:
                print(f"Warning: cannot check raw copy for {remote_name}; keeping remote delete pending: {ex}")
                keep.append(e); kept += 1; continue

        if final_exists and ((is_processed and raw_exists) or force_remote):
            try:
                result = client.delete_files(project_id=proj_id, glob_patterns=[remote_name], throw_on_error=True)
                if not result.get(remote_name):
                    print(f"No matching remote photo for {remote_name}. Keeping the entry pending.")
                    keep.append(e)
                    kept += 1
                    continue
                deleted_remote += 1
            except Exception as ex:
                print(f"Warning: remote delete failed for {remote_name} in project {proj_id}: {ex}")
                keep.append(e); kept += 1; continue

            if raw_exists and not args.keep_raw:
                try:
                    raw_path.unlink(missing_ok=True)
                    removed_raw += 1
                except Exception as ex:
                    print(f"Warning: couldn't remove raw {raw_path}: {ex}")

        else:
            keep.append(e); kept += 1

    save_json_atomic(keep, manifest_path)
    print(
        "Finalize: "
        f"remote_deleted={deleted_remote}, "
        f"raw_removed={removed_raw}, "
        f"still_pending_project={kept}, "
        f"skipped_other_projects={skipped_other}, "
        f"manifest_total_remaining={len(keep)}"
    )
    ts_path = os.path.join(data_path, ".last_finalize")
    with open(ts_path, "w", encoding="utf-8") as f:
        f.write(datetime.utcnow().isoformat()+"Z")
    print(f"Wrote: {ts_path}")

if __name__ == "__main__":
    main()
