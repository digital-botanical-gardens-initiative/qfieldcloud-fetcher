import sys
from urllib.parse import urlsplit

import pytest
import requests

from qfieldcloud_fetcher import db_updater, directus_link_maker


class Response:
    status_code = 200
    text = "{}"

    def __init__(self, data):
        self.data = data

    def json(self):
        return {"data": self.data}


class Directus(requests.Session):
    def __init__(self, field_rows, dried_rows=(), page_limit=None, data_types=None):
        super().__init__()
        self.field_rows = field_rows
        self.dried_rows = dried_rows
        self.page_limit = page_limit
        self.data_types = data_types or {}
        self.creates = []
        self.patches = []

    def get(self, url, params=None, **kwargs):
        path = urlsplit(url).path.strip("/").split("/")
        if path[-2:] == ["fields", "Field_Data"]:
            return Response([{"field": name, "schema": {"data_type": kind}} for name, kind in self.data_types.items()])
        collection = path[-1]
        if collection == "Dried_Samples_Data":
            assert params["filter[field_data][_null]"] == "true"
            rows = self.dried_rows
        else:
            assert collection == "Field_Data"
            if "filter[sample_id][_eq]" in params:
                sample_codes = [params["filter[sample_id][_eq]"]]
            else:
                sample_codes = params["filter[sample_id][_in]"].split(",")
            rows = [row for row in self.field_rows if row["sample_id"] in sample_codes]
            if "filter[qfield_project][_eq]" in params:
                rows = [row for row in rows if row["qfield_project"] == params["filter[qfield_project][_eq]"]]
        rows = rows[params.get("offset", 0):]
        if self.page_limit is not None:
            rows = rows[:self.page_limit]
        if params.get("limit", -1) >= 0:
            rows = rows[:params["limit"]]
        fields = {name.split(".")[0] for name in params["fields"].split(",")}
        return Response([{key: value for key, value in row.items() if "*" in fields or key in fields} for row in rows])

    def post(self, url, json, **kwargs):
        if url.endswith("/auth/login"):
            return Response({"access_token": "offline"})
        assert url.rstrip("/").endswith("/items/Field_Data")
        self.creates.append(json)
        return Response(json)

    def patch(self, url, json, **kwargs):
        if url.rstrip("/").endswith("/items/Field_Data"):
            filters = json["query"]["filter"]
            matches = [row for row in self.field_rows if all(row[key] == condition["_eq"] for key, condition in filters.items())]
            for row in matches:
                self.patches.append((str(row["id"]), json["data"]))
            return Response([{"id": row["id"]} for row in matches])
        self.patches.append((url.rsplit("/", 1)[1], json))
        return Response(json)


@pytest.mark.parametrize(("options", "answer", "patch_ids"), [
    ([], None, []),
    (["--interactive"], "n", []),
    (["--interactive"], "perhaps", []),
    (["--interactive"], EOFError, []),
    (["--interactive"], "yes", ["12", "15"]),
    (["--allow-existing-sample-id-overwrite"], None, ["12", "15"]),
    (["--interactive", "--allow-existing-sample-id-overwrite"], "no", []),
])
def test_import_requires_consent_and_project_ownership(tmp_path, monkeypatch, capsys, options, answer, patch_ids):
    directus = Directus([
        {"id": 11, "sample_id": "foreign", "qfield_project": "South", "taxon_name": "Old"},
        {"id": 12, "sample_id": "local", "qfield_project": "North", "taxon_name": "Old"},
        {"id": 13, "sample_id": "unknown", "qfield_project": None, "taxon_name": "Old"},
        {"id": 14, "sample_id": "shared", "qfield_project": "South", "taxon_name": "Old"},
        {"id": 15, "sample_id": "shared", "qfield_project": "North", "taxon_name": "Old"},
        {"id": 16, "sample_id": "duplicate", "qfield_project": "North", "taxon_name": "Old"},
        {"id": 17, "sample_id": "duplicate", "qfield_project": "North", "taxon_name": "Old"},
    ], page_limit=1)
    selected = tmp_path / "North"
    selected.mkdir()
    (selected / "observations.csv").write_text(
        "sample_id,taxon_name\nnew,New\nforeign,New\nlocal,New\nunknown,New\nshared,New\nduplicate,New\n"
    )
    other = tmp_path / "South"
    other.mkdir()
    (other / "observations.csv").write_text("sample_id\nother-project\n")
    monkeypatch.setattr(db_updater, "out_csv_path", str(tmp_path))
    monkeypatch.setattr(db_updater, "directus_instance", "https://directus.invalid")
    monkeypatch.setattr(db_updater.requests, "Session", lambda: directus)
    monkeypatch.setattr(sys, "argv", ["db_updater.py", "--project", "North", *options])
    prompts = []

    def respond(prompt):
        assert answer is not None
        assert not directus.creates and not directus.patches
        preview = capsys.readouterr().out + prompt
        for detail in ("North", "South", "foreign", "local", "unknown", "shared", "duplicate", "12", "15"):
            assert detail in preview
        assert "2 existing with different values" in preview
        prompts.append(prompt)
        if answer is EOFError:
            raise EOFError
        return answer

    monkeypatch.setattr("builtins.input", respond)
    db_updater.main()

    assert len(prompts) == (1 if "--interactive" in options else 0)
    assert directus.creates == [{"sample_id": "new", "taxon_name": "New", "qfield_project": "North"}]
    assert [identifier for identifier, _ in directus.patches] == patch_ids
    assert all(payload == {"taxon_name": "New"} for _, payload in directus.patches)


def test_import_asks_only_about_records_whose_stored_values_would_change(tmp_path, monkeypatch, capsys):
    stored = {
        "qfield_project": "North",
        "taxon_name": "Abies alba",
        "herbivory_percent": 12.5,
        "latitude": 6.7767262,
        "longitude": 46.9277,
        "date": "20260702105706",
        "geometry": {"type": "Point", "coordinates": [6.776726089451802, 46.92769961266599]},
    }
    directus = Directus(
        [{"id": 11, "sample_id": "fung_000001", **stored}, {"id": 12, "sample_id": "fung_000002", **stored}],
        data_types={
            "taxon_name": "character varying",
            "herbivory_percent": "real",
            "latitude": "real",
            "longitude": "real",
            "date": "bigint",
            "geometry": "POINT",
        },
    )
    selected = tmp_path / "North"
    selected.mkdir()
    (selected / "observations.csv").write_text(
        "sample_id,taxon_name,herbivory_percent,date,temperature_c,geometry,latitude,longitude\n"
        "fung_000001,Abies alba,12.5,20260702105706,14,POINT,6.7767260894518015,46.92769961266599\n"
        "fung_000002,Picea abies,20,20260702105706,14,POINT,6.7767260894518015,46.92769961266599\n"
    )
    monkeypatch.setattr(db_updater, "out_csv_path", str(tmp_path))
    monkeypatch.setattr(db_updater, "directus_instance", "https://directus.invalid")
    monkeypatch.setattr(requests, "Session", lambda: directus)
    monkeypatch.setattr(sys, "argv", ["db_updater.py", "--project", "North", "--interactive"])
    prompts = []

    def approve(prompt):
        prompts.append(capsys.readouterr().out + prompt)
        return "y"

    monkeypatch.setattr("builtins.input", approve)
    db_updater.main()

    assert len(prompts) == 1
    preview = prompts[0]
    assert "fung_000001" not in preview
    for detail in ("fung_000002", "taxon_name", "'Abies alba'", "'Picea abies'", "herbivory_percent", "12.5", "20"):
        assert detail in preview
    for unchanged in ("latitude", "longitude", "date:", "geometry", "temperature_c"):
        assert unchanged not in preview
    assert "1 existing with different values" in preview
    assert "1 existing with identical values" in preview
    assert "overwrite" in preview.lower() and "existing data in directus" in preview.lower()
    assert directus.patches == [("12", {"taxon_name": "Picea abies", "herbivory_percent": 20})]
    assert directus.creates == []


@pytest.mark.parametrize(("arguments", "links"), [
    (["--project", "North"], [{"id": 21, "field_data": 11}]),
    ([], [{"id": 21, "field_data": 11}, {"id": 22, "field_data": 12}]),
])
def test_linker_only_links_globally_unambiguous_codes_in_scope(tmp_path, monkeypatch, arguments, links):
    directus = Directus([
        {"id": 11, "sample_id": "local", "qfield_project": "North"},
        {"id": 12, "sample_id": "foreign", "qfield_project": "South"},
        {"id": 13, "sample_id": "shared", "qfield_project": "North"},
        {"id": 14, "sample_id": "shared", "qfield_project": "South"},
        {"id": 15, "sample_id": "duplicate", "qfield_project": "North"},
        {"id": 16, "sample_id": "duplicate", "qfield_project": "North"},
    ], [
        {"id": 21, "sample_container": {"id": 31, "container_id": "local"}},
        {"id": 22, "sample_container": {"id": 32, "container_id": "foreign"}},
        {"id": 23, "sample_container": {"id": 33, "container_id": "shared"}},
        {"id": 24, "sample_container": {"id": 34, "container_id": "duplicate"}},
        {"id": 25, "sample_container": {"id": 35, "container_id": "missing"}},
    ], page_limit=1)
    monkeypatch.setenv("DIRECTUS_INSTANCE", "https://directus.invalid")
    monkeypatch.setenv("DIRECTUS_USERNAME", "offline")
    monkeypatch.setenv("DIRECTUS_PASSWORD", "offline")
    monkeypatch.setenv("DATA_PATH", str(tmp_path))
    monkeypatch.setattr(requests, "Session", lambda: directus)

    assert directus_link_maker.main([*arguments, "--batch-size", "2"]) == 0
    assert directus.patches == [("Dried_Samples_Data", links)]


def test_import_does_not_overwrite_record_reassigned_during_confirmation(tmp_path, monkeypatch):
    field_row = {"id": 11, "sample_id": "sample", "qfield_project": "North", "taxon_name": "Old"}
    directus = Directus([field_row])
    selected = tmp_path / "North"
    selected.mkdir()
    (selected / "observations.csv").write_text("sample_id,taxon_name\nsample,New\n")
    monkeypatch.setattr(db_updater, "out_csv_path", str(tmp_path))
    monkeypatch.setattr(db_updater, "directus_instance", "https://directus.invalid")
    monkeypatch.setattr(requests, "Session", lambda: directus)
    monkeypatch.setattr(sys, "argv", ["db_updater.py", "--project", "North", "--interactive"])

    prompts = []

    def approve_after_reassignment(prompt):
        prompts.append(prompt)
        field_row["qfield_project"] = "South"
        return "yes"

    monkeypatch.setattr("builtins.input", approve_after_reassignment)
    db_updater.main()

    assert len(prompts) == 1
    assert directus.patches == []
    assert directus.creates == []
