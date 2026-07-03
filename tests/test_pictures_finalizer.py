from pathlib import Path

from qfieldcloud_fetcher.pictures_finalizer import final_picture_exists


def test_final_picture_exists_requires_file_under_nextcloud_pictures(tmp_path):
    final_path = tmp_path / "pictures" / "project" / "layer" / "photo.jpg"
    final_path.parent.mkdir(parents=True)
    final_path.write_bytes(b"jpg")

    exists, path = final_picture_exists(
        {"final_path": str(final_path), "final_name": "photo.jpg"},
        str(tmp_path),
        "project",
        "layer",
    )

    assert exists is True
    assert path == final_path


def test_final_picture_exists_rejects_file_outside_nextcloud_pictures(tmp_path):
    outside_path = tmp_path / "pictures_raw" / "project" / "layer" / "photo.jpg"
    outside_path.parent.mkdir(parents=True)
    outside_path.write_bytes(b"jpg")

    exists, path = final_picture_exists(
        {"final_path": str(outside_path), "final_name": "missing.jpg"},
        str(tmp_path),
        "project",
        "layer",
    )

    assert exists is False
    assert path == outside_path


def test_final_picture_exists_can_derive_path_from_final_name(tmp_path):
    final_path = tmp_path / "pictures" / "project" / "layer" / "derived.jpg"
    final_path.parent.mkdir(parents=True)
    final_path.write_bytes(b"jpg")

    exists, path = final_picture_exists(
        {"final_name": "derived.jpg"},
        str(tmp_path),
        "project",
        "layer",
    )

    assert exists is True
    assert path == final_path
