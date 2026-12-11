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
    def __init__(self, field_rows, dried_rows=(), page_limit=None):
        super().__init__()
        self.field_rows = field_rows
        self.dried_rows = dried_rows
        self.page_limit = page_limit
        self.creates = []
        self.patches = []

    def get(self, url, params, **kwargs):
        collection = urlsplit(url).path.strip("/").split("/")[-1]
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
        return Response([{key: value for key, value in row.items() if key in fields} for row in rows])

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
        {"id": 11, "sample_id": "foreign", "qfield_project": "South"},
        {"id": 12, "sample_id": "local", "qfield_project": "North"},
        {"id": 13, "sample_id": "unknown", "qfield_project": None},
        {"id": 14, "sample_id": "shared", "qfield_project": "South"},
        {"id": 15, "sample_id": "shared", "qfield_project": "North"},
        {"id": 16, "sample_id": "duplicate", "qfield_project": "North"},
        {"id": 17, "sample_id": "duplicate", "qfield_project": "North"},
    ], page_limit=1)
    selected = tmp_path / "North"
    selected.mkdir()
    (selected / "observations.csv").write_text("sample_id\nnew\nforeign\nlocal\nunknown\nshared\nduplicate\n")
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
        assert "2 eligible" in preview
        prompts.append(prompt)
        if answer is EOFError:
            raise EOFError
        return answer

    monkeypatch.setattr("builtins.input", respond)
    db_updater.main()

    assert len(prompts) == (1 if "--interactive" in options else 0)
    assert directus.creates == [{"sample_id": "new", "qfield_project": "North"}]
    assert [identifier for identifier, _ in directus.patches] == patch_ids
    assert all(payload["qfield_project"] == "North" for _, payload in directus.patches)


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
    field_row = {"id": 11, "sample_id": "sample", "qfield_project": "North"}
    directus = Directus([field_row])
    selected = tmp_path / "North"
    selected.mkdir()
    (selected / "observations.csv").write_text("sample_id\nsample\n")
    monkeypatch.setattr(db_updater, "out_csv_path", str(tmp_path))
    monkeypatch.setattr(db_updater, "directus_instance", "https://directus.invalid")
    monkeypatch.setattr(requests, "Session", lambda: directus)
    monkeypatch.setattr(sys, "argv", ["db_updater.py", "--project", "North", "--interactive"])

    def approve_after_reassignment(prompt):
        field_row["qfield_project"] = "South"
        return "yes"

    monkeypatch.setattr("builtins.input", approve_after_reassignment)
    db_updater.main()

    assert directus.patches == []
    assert directus.creates == []
