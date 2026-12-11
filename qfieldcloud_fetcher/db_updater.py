import argparse
import math
import os
import struct
import typing
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

import pandas as pd
import requests
from dotenv import load_dotenv

from qfieldcloud_fetcher.directus_queries import iter_items

load_dotenv()

# Access the environment variables
directus_instance = os.getenv("DIRECTUS_INSTANCE")
directus_email = os.getenv("DIRECTUS_USERNAME")
directus_password = os.getenv("DIRECTUS_PASSWORD")
data_path = os.getenv("DATA_PATH")

# Construct folders paths
out_csv_path = f"{data_path}/formatted_csv"


@dataclass
class PreparedObservation:
    sample_code: str
    project: str
    filename: str
    observation: dict[str, object]


@dataclass
class Overwrite:
    identifier: str | int
    changes: dict[str, tuple[object, object]]
    """Each changed field with its stored Directus value and the QField value replacing it."""


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Create new observations from formatted CSVs in Directus.")
    parser.add_argument("--project", default=None, help="Only process a single project folder by name.")
    parser.add_argument("--progress-every", type=int, default=100, help="Print progress every N rows.")
    parser.add_argument("--interactive", action="store_true", help="Review collisions and confirm same-project overwrites.")
    parser.add_argument(
        "--allow-existing-sample-id-overwrite",
        action="store_true",
        help="Overwrite uniquely matched same-project observations. With --interactive, confirmation is still required.",
    )
    return parser.parse_args()


def sanitize_value(value: object) -> object:
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        return None if math.isnan(value) else float(value)
    return value


def build_observation(obs: dict[str, object], project: str) -> dict[str, object]:
    observation: dict[str, object] = {}
    for column, value in obs.items():
        clean_column = column.replace(".", "_").replace("(", "").replace(")", "")
        if column == "geometry":
            latitude = obs.get("latitude")
            longitude = obs.get("longitude")
            if latitude is not None and longitude is not None:
                observation["geometry"] = {
                    "type": "Point",
                    "coordinates": [latitude, longitude],
                }
            else:
                observation["geometry"] = None
            continue
        observation[clean_column] = sanitize_value(value)

    observation["qfield_project"] = project
    return observation


def collect_observations(args: argparse.Namespace) -> list[PreparedObservation]:
    prepared: list[PreparedObservation] = []
    seen_sample_ids: dict[str, tuple[str, str]] = {}
    file_count = 0

    for root, _dirs, files in os.walk(out_csv_path):
        project = os.path.basename(root)
        if args.project is not None and (project != args.project or os.path.dirname(root) != out_csv_path):
            continue

        for filename in files:
            if not filename.endswith(".csv") or filename == "SBL_20004_2022_EPSG:4326.csv":
                continue

            file_count += 1
            constructed_path = root + "/" + filename
            df = pd.read_csv(constructed_path)

            if df.empty:
                continue

            total_rows = len(df)
            print(f"Preparing {constructed_path} (rows={total_rows})")
            project = root.split("/")[-1]
            df["qfield_project"] = project

            for i in range(len(df)):
                if args.progress_every > 0 and i > 0 and i % args.progress_every == 0:
                    print(f"Progress {constructed_path}: {i}/{total_rows}")

                obs = df.iloc[i].to_dict()
                sample_code = obs.get("sample_id")
                if sample_code is None or (isinstance(sample_code, float) and math.isnan(sample_code)):
                    print(f"sample_id null for project {project}, file {filename}, row={i + 1}")
                    continue

                sample_code = str(sample_code).strip()
                if not sample_code:
                    print(f"sample_id empty for project {project}, file {filename}, row={i + 1}")
                    continue

                if sample_code in seen_sample_ids:
                    first_project, first_file = seen_sample_ids[sample_code]
                    raise SystemExit(
                        "Duplicate sample_id found in input CSVs before any Directus write:\n"
                        f"sample_id={sample_code}\n"
                        f"first_seen={first_project}/{first_file}\n"
                        f"duplicate={project}/{filename}\n"
                        "Fix the source data before retrying."
                    )
                seen_sample_ids[sample_code] = (project, filename)

                prepared.append(
                    PreparedObservation(
                        sample_code=sample_code,
                        project=project,
                        filename=filename,
                        observation=build_observation(obs, project),
                    )
                )

    print(f"Preparation finished. Files processed: {file_count}, observations prepared: {len(prepared)}")
    return prepared


def find_existing_sample_ids(
    session: requests.Session,
    directus_api: str,
    sample_codes: typing.Iterable[str],
) -> dict[str, list[dict[str, object]]]:
    collisions: dict[str, list[dict[str, object]]] = {}
    for sample_code in sample_codes:
        params = {
            "filter[sample_id][_eq]": sample_code,
            "fields": "*",
        }
        data = list(iter_items(session, directus_api, params))
        if data:
            collisions[sample_code] = data
    return collisions


def field_data_types(session: requests.Session, fields_api: str) -> dict[str, str | None]:
    """Map each field of a Directus collection to its database column type, such as `real` or `bigint`."""
    response = session.get(fields_api, timeout=(10, 60))
    if response.status_code != 200:
        print(f"Reading the Directus field types failed: {response.status_code} - {response.text[:500]}")
        raise SystemExit(1)
    return {field["field"]: (field.get("schema") or {}).get("data_type") for field in response.json()["data"]}


def _float32(value: int | float | str) -> float:
    return float(struct.unpack("f", struct.pack("f", float(value)))[0])


def _same_coordinates(stored: object, incoming: object) -> bool:
    if isinstance(stored, list) and isinstance(incoming, list):
        return len(stored) == len(incoming) and all(map(_same_coordinates, stored, incoming))
    # PostGIS can return a coordinate one binary digit away from the double it stored.
    return (
        isinstance(stored, (int, float))
        and isinstance(incoming, (int, float))
        and math.isclose(stored, incoming, rel_tol=1e-12)
    )


def same_stored_value(data_type: str | None, stored: object, incoming: object) -> bool:
    """Tell whether writing `incoming` leaves the value Directus returned as `stored` unchanged."""
    if stored == incoming:
        return True
    if isinstance(stored, dict) and isinstance(incoming, dict):
        return stored.get("type") == incoming.get("type") and _same_coordinates(
            stored.get("coordinates"), incoming.get("coordinates")
        )
    if (
        isinstance(incoming, bool)
        or not isinstance(incoming, (int, float))
        or not isinstance(stored, (int, float, str))
    ):
        return False
    try:
        # A `real` column keeps a single-precision float, and Directus returns `bigint` and `numeric` as text.
        if data_type == "real":
            return _float32(stored) == _float32(incoming)
        return Decimal(str(stored)) == Decimal(str(incoming))
    except (ValueError, OverflowError, InvalidOperation):
        return False


def changed_fields(
    observation: dict[str, object],
    record: dict[str, object],
    data_types: dict[str, str | None],
) -> dict[str, tuple[object, object]]:
    """List the fields whose QField value would replace a different value stored in the Directus record."""
    return {
        field: (record[field], value)
        for field, value in observation.items()
        if field in record and not same_stored_value(data_types.get(field), record[field], value)
    }


def _brief(value: object, limit: int = 60) -> str:
    text = repr(value)
    return text if len(text) <= limit else f"{text[: limit - 3]}..."


def _print_changes(item: PreparedObservation, row: dict[str, object], overwrite: Overwrite) -> None:
    print(
        f"{item.project}/{item.filename} sample_id={item.sample_code} directus_id={overwrite.identifier}, "
        f"date_updated={row.get('date_updated')}: {len(overwrite.changes)} field(s) differ"
    )
    for field, (stored, incoming) in overwrite.changes.items():
        print(f"    {field}: Directus {_brief(stored)} -> QField {_brief(incoming)}")


def _confirm_overwrite(count: int) -> bool:
    print(
        "\n!!! Answering y OVERWRITES EXISTING DATA IN DIRECTUS !!!\n"
        f"In the {count} existing Directus record(s) listed above, each Directus value shown "
        "is replaced by the QField value next to it.\n"
        "Answering N or pressing Enter leaves every existing Directus record as it is."
    )
    try:
        answer = input(f"Overwrite existing data in {count} Directus record(s)? [y/N] ")
    except EOFError:
        return False
    return answer.strip().lower() in {"y", "yes"}


def approved_overwrites(
    prepared: list[PreparedObservation],
    collisions: dict[str, list[dict[str, object]]],
    data_types: dict[str, str | None],
    args: argparse.Namespace,
) -> dict[str, Overwrite]:
    changed: dict[str, Overwrite] = {}
    identical = 0
    for item in prepared:
        rows = collisions.get(item.sample_code)
        if not rows:
            continue
        same_project_count = sum(row.get("qfield_project") == item.project for row in rows)
        for row in rows:
            identifier = row.get("id")
            if row.get("qfield_project") != item.project:
                decision = "skip (different or unknown project)"
            elif same_project_count != 1:
                decision = "skip (multiple same-project matches)"
            elif not isinstance(identifier, (int, str)):
                decision = "skip (missing Directus ID)"
            else:
                changes = changed_fields(item.observation, row, data_types)
                if changes:
                    changed[item.sample_code] = Overwrite(identifier, changes)
                    _print_changes(item, row, changed[item.sample_code])
                else:
                    identical += 1
                continue
            print(
                f"{item.project}/{item.filename} sample_id={item.sample_code} "
                f"matches directus_id={identifier}, qfield_project={row.get('qfield_project')}, "
                f"date_updated={row.get('date_updated')} — {decision}"
            )

    print(
        f"Import preview: {len(prepared) - len(collisions)} new, "
        f"{len(changed)} existing with different values (listed above), "
        f"{identical} existing with identical values (left untouched), "
        f"{len(collisions) - len(changed) - identical} existing sample IDs without a unique same-project target."
    )
    if args.interactive and changed:
        return changed if _confirm_overwrite(len(changed)) else {}
    if args.allow_existing_sample_id_overwrite:
        return changed
    return {}


def main() -> None:
    args = parse_args()
    if args.project:
        print(f"Filtering to project: {args.project}")

    prepared = collect_observations(args)
    if not prepared:
        print("No observations to import.")
        return

    # Create a session object for making requests
    session = requests.Session()

    # Send a POST request to the login endpoint
    directus_login = f"{directus_instance}/auth/login"
    response = session.post(directus_login, json={"email": directus_email, "password": directus_password}, timeout=(10, 30))

    # Test if connection is successful
    if response.status_code != 200:
        print("Connection to Directus failed")
        print(f"Error: {response.status_code} - {response.text}")
        raise SystemExit(1)

    print("Connection to Directus successful")

    # Construct the API endpoint
    collection_name = "Field_Data"
    directus_api = f"{directus_instance}/items/{collection_name}/"

    # Stores the access token
    data = response.json()["data"]
    directus_token = data["access_token"]

    # Construct headers with authentication token
    session.headers.update({
        "Authorization": f"Bearer {directus_token}",
        "Content-Type": "application/json",
    })

    collisions = find_existing_sample_ids(
        session=session,
        directus_api=directus_api,
        sample_codes=(item.sample_code for item in prepared),
    )
    data_types = field_data_types(session, f"{directus_instance}/fields/{collection_name}")
    overwrites = approved_overwrites(prepared, collisions, data_types, args)

    created = 0
    updated = 0
    skipped = 0
    unconfirmed = 0
    for item in prepared:
        if item.sample_code in collisions:
            overwrite = overwrites.get(item.sample_code)
            if overwrite is None:
                skipped += 1
                continue

            target = {
                "id": {"_eq": overwrite.identifier},
                "sample_id": {"_eq": item.sample_code},
                "qfield_project": {"_eq": item.project},
            }
            replacement = {field: incoming for field, (_stored, incoming) in overwrite.changes.items()}
            response_patch = session.patch(
                url=directus_api,
                params={"fields": "id"},
                json={"query": {"filter": target}, "data": replacement},
                timeout=(10, 120),
            )
            if response_patch.status_code not in (200, 204):
                print(
                    f"Error patching observation with id {item.sample_code}, project {item.project}, file {item.filename}: "
                    f"{response_patch.status_code} - {response_patch.text}"
                )
                raise SystemExit(1)
            if response_patch.status_code == 204:
                unconfirmed += 1
            elif response_patch.json()["data"]:
                updated += 1
            else:
                skipped += 1
                print(f"Skipped {item.project}/{item.sample_code} because the approved record no longer matches.")
            continue

        response_post = session.post(url=directus_api, json=item.observation, timeout=(10, 120))
        if response_post.status_code not in (200, 201):
            print(
                f"Error posting observation with id {item.sample_code}, project {item.project}, file {item.filename}: "
                f"{response_post.status_code} - {response_post.text}"
            )
            raise SystemExit(1)
        created += 1

    print(f"Import finished. New Directus records created: {created}, updated: {updated}, skipped_existing: {skipped}")
    if unconfirmed:
        print(f"Directus accepted {unconfirmed} update request(s) without reporting which records matched.")


if __name__ == "__main__":
    main()
