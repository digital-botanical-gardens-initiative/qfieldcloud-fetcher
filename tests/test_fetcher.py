import hashlib
import json
import sys
from io import BytesIO

import pytest
from requests import Response

from qfieldcloud_fetcher import fetcher
from qfieldcloud_fetcher.fetcher import jpg_layer_and_file_name


def test_jpg_layer_and_file_name_with_layer():
    assert jpg_layer_and_file_name("DCIM/observations/IMG_0001.JPG") == ("observations", "IMG_0001.JPG")


def test_jpg_layer_and_file_name_with_flat_dcim_file():
    assert jpg_layer_and_file_name("DCIM/IMG_0001.JPG") == ("unknown", "IMG_0001.JPG")


def test_jpg_layer_and_file_name_with_url_and_nested_file_path():
    url = "https://example.org/qfieldcloud/api/v1/files/project-id/DCIM/observations/subdir/IMG_0001.JPG"

    assert jpg_layer_and_file_name(url) == ("observations", "subdir/IMG_0001.JPG")


def test_jpg_layer_and_file_name_without_dcim():
    assert jpg_layer_and_file_name("IMG_0001.JPG") == ("unknown", "IMG_0001.JPG")


FILES_URL = "https://cloud.invalid/api/v1/files/"


@pytest.fixture
def run_fetch(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_PATH", str(tmp_path))
    monkeypatch.setenv("QFIELDCLOUD_INSTANCE", "https://cloud.invalid")
    monkeypatch.setenv("QFIELDCLOUD_USERNAME", "test")
    monkeypatch.setenv("QFIELDCLOUD_PASSWORD", "test")
    monkeypatch.setattr(fetcher, "load_dotenv", lambda: None)

    def run(*arguments, names=("Alpine", "Lake District", "Forest"), answers=(), failures=(), photos=()):
        class Cloud:
            def login(self, **credentials):
                return {"token": "test"}

            def list_projects(self):
                return [{"id": str(index), "name": name} for index, name in enumerate(names, 1)]

            def list_remote_files(self, project_id):
                checksum = hashlib.md5(project_id.encode()).hexdigest()
                return [{"name": filename, "md5sum": checksum} for filename in ("plants.gpkg", *photos)]

        def send(request, **options):
            project_id = request.url.removeprefix(FILES_URL).split("/")[0]
            response = Response()
            response.status_code = 404 if project_id in failures else 200
            response.raw = BytesIO(project_id.encode())
            return response

        replies = iter(answers)
        monkeypatch.setattr("builtins.input", lambda prompt: next(replies))
        monkeypatch.setattr(fetcher.sdk, "Client", lambda **options: Cloud())
        monkeypatch.setattr(fetcher.SESSION, "send", send)
        monkeypatch.setattr(fetcher.time, "sleep", lambda delay: None)
        monkeypatch.setattr(sys, "argv", ["fetcher", *arguments])
        fetcher.main()

    return run


@pytest.mark.parametrize("name", ["", ".", "..", "../Alpine", "nest/Alpine", r"nest\Alpine", "name\nsplit", "é" * 200])
def test_invalid_project_cannot_clear_an_earlier_selection(tmp_path, run_fetch, name):
    existing = tmp_path / "in" / "gpkg" / "Alpine" / "plants.gpkg"
    existing.parent.mkdir(parents=True)
    existing.write_bytes(b"existing")
    with pytest.raises(SystemExit, match="directory name"):
        run_fetch("--interactive", names=("Alpine", name), answers=("l",))
    assert existing.read_bytes() == b"existing"
    assert not (tmp_path / "in" / "pictures").exists()


@pytest.mark.parametrize(
    ("arguments", "answers"),
    [(("--project", "Alpine"), ()), (("--interactive",), ("p", "Alpine")), (("--interactive",), ("s", "1"))],
)
def test_duplicate_cloud_name_cannot_identify_local_project(tmp_path, run_fetch, arguments, answers):
    with pytest.raises(SystemExit, match="Ambiguous"):
        run_fetch(*arguments, names=("Alpine", "Alpine"), answers=answers)
    assert not (tmp_path / "in").exists()


def test_number_selection_downloads_each_project_once_in_pick_order(tmp_path, run_fetch):
    run_fetch("--interactive", answers=("s", "3,1,3"))
    summary = json.loads((tmp_path / "last_fetch_summary.json").read_text())
    assert summary["projects_selected"] == ["Lake District", "Alpine"]
    assert summary["downloaded_files"] == 2
    assert not (tmp_path / "in" / "gpkg" / "Forest").exists()


def test_partial_fetch_leaves_other_projects_changed(tmp_path, run_fetch):
    lake_file = FILES_URL + "2/plants.gpkg"
    previous = {"md5": "old-lake", "downloaded_at": "yesterday"}
    state_file = tmp_path / "state.json"
    state_file.write_text(json.dumps({"files": {lake_file: previous}}))

    run_fetch("--interactive", answers=("p", "Alpine"))
    saved = json.loads(state_file.read_text())["files"]
    assert saved[lake_file] == previous
    assert FILES_URL + "3/plants.gpkg" not in saved

    run_fetch("--interactive", answers=("a",))
    summary = json.loads((tmp_path / "last_fetch_summary.json").read_text())
    assert summary["projects_selected"] == ["Lake District", "Forest"]


def test_failed_download_remains_eligible_for_incremental_fetch(tmp_path, run_fetch):
    run_fetch("--mode", "all")
    with pytest.raises(SystemExit) as failure:
        run_fetch("--project", "Alpine", failures=("1",))
    assert failure.value.code == 1

    run_fetch("--interactive", answers=("a",))
    summary = json.loads((tmp_path / "last_fetch_summary.json").read_text())
    assert summary["projects_selected"] == ["Alpine"]
    assert (tmp_path / "in" / "gpkg" / "Alpine" / "plants.gpkg").read_bytes() == b"1"


def test_run_specific_summaries_survive_later_selections(tmp_path, run_fetch):
    default = tmp_path / "last_fetch_summary.json"
    selected = tmp_path / "first.json"
    skipped = tmp_path / "second.json"
    run_fetch("--interactive", "--summary-file", str(selected), answers=("p", "Lake District"))
    first = json.loads(selected.read_text())
    assert first == json.loads(default.read_text())
    assert first["projects_selected"] == ["Lake District"]
    assert first["had_changes"] is True

    run_fetch("--interactive", "--summary-file", str(skipped), answers=("n",))
    second = json.loads(skipped.read_text())
    assert second == json.loads(default.read_text())
    assert second["projects_selected"] == []
    assert second["had_changes"] is False
    assert json.loads(selected.read_text()) == first


def test_unattended_dry_run_preserves_inputs_and_never_prompts(tmp_path, run_fetch):
    run_fetch("--project", "Alpine")
    existing = tmp_path / "in" / "gpkg" / "Alpine" / "plants.gpkg"
    existing.write_bytes(b"local")
    state = tmp_path / "state.json"
    previous_state = state.read_bytes()
    manifest = tmp_path / "pending_remote_deletes.json"
    manifest.write_text("[]")

    run_fetch("--dry-run", "--mode", "all", "--clean-pictures", "--summary-file", str(tmp_path / "preview.json"))
    summary = json.loads((tmp_path / "preview.json").read_text())
    assert summary["projects_selected"] == ["Alpine", "Lake District", "Forest"]
    assert summary["had_changes"] is False
    assert existing.read_bytes() == b"local"
    assert not (tmp_path / "in" / "gpkg" / "Forest").exists()
    assert manifest.read_text() == "[]"
    assert state.read_bytes() == previous_state
    assert (tmp_path / ".qfc_changed").exists()


def test_a_project_directory_cannot_alias_another_project(tmp_path, run_fetch):
    pictures = tmp_path / "in" / "pictures"
    (pictures / "Forest").mkdir(parents=True)
    (pictures / "Alpine").symlink_to(pictures / "Forest", target_is_directory=True)
    with pytest.raises(SystemExit, match="symbolic link"):
        run_fetch("--project", "Alpine")
    assert not (pictures / "Forest" / "plants").exists()
    assert not (tmp_path / "in" / "gpkg").exists()


@pytest.mark.parametrize("layer", ["..", "linked"])
def test_photo_layer_stays_in_selected_project(tmp_path, run_fetch, layer):
    pictures = tmp_path / "in" / "pictures"
    (pictures / "Forest").mkdir(parents=True)
    (pictures / "Alpine").mkdir()
    (pictures / "Alpine" / "linked").symlink_to(pictures / "Forest", target_is_directory=True)
    with pytest.raises(SystemExit, match="layer"):
        run_fetch("--project", "Alpine", photos=(f"DCIM/{layer}/sample.jpg",))
    assert not (pictures / "Forest" / "sample.jpg").exists()
    assert not (pictures / "sample.jpg").exists()
    assert not (tmp_path / "in" / "gpkg").exists()


def test_photo_resume_never_writes_to_another_projects_file(tmp_path, run_fetch):
    pictures = tmp_path / "in" / "pictures"
    other = pictures / "Forest" / "sample.jpg"
    other.parent.mkdir(parents=True)
    other.touch()
    layer = pictures / "Alpine" / "plants"
    layer.mkdir(parents=True)
    (layer / "sample.jpg.part").symlink_to(other)
    with pytest.raises(SystemExit, match="partial download"):
        run_fetch("--project", "Alpine", photos=("DCIM/plants/sample.jpg",))
    assert other.read_bytes() == b""
