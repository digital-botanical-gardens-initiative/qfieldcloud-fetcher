import json
import sys

import pytest

from qfieldcloud_fetcher import pictures_finalizer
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


@pytest.mark.parametrize(('answer', 'remote_present'), [('yes', True), ('no', True), ('', True), (None, True), ('yes', False)])
@pytest.mark.parametrize(('remote', 'layer', 'local_name'), [
    ('DCIM/layer/image.jpg', 'layer', 'image.jpg'),
    ('DCIM/image.jpg', 'unknown', 'image.jpg'),
    ('DCIM/layer/nested/image.jpg', 'layer', 'nested_image.jpg'),
])
def test_scoped_remote_deletion_needs_consent_and_keeps_raw(tmp_path, monkeypatch, answer, remote, layer, local_name, remote_present):
    for variable in ('DATA_PATH', 'NEXTCLOUD_FOLDER'):
        monkeypatch.setenv(variable, str(tmp_path))
    for variable in ('QFIELDCLOUD_INSTANCE', 'QFIELDCLOUD_USERNAME', 'QFIELDCLOUD_PASSWORD'):
        monkeypatch.setenv(variable, 'offline')
    for variable in ('ENABLE_REMOTE_DELETE', 'FORCE_REMOTE_DELETE'):
        monkeypatch.setenv(variable, '1')
    manifest = tmp_path / 'pending_remote_deletes.json'
    entries = [{'project_name': project, 'project_id': project, 'remote_name': remote}
               for project in ('Selected', 'Other')]
    manifest.write_text(json.dumps(entries))
    raw_path = tmp_path / 'pictures_raw' / 'Selected' / layer / local_name
    final_path = tmp_path / 'pictures' / 'Selected' / layer / local_name
    for path in (raw_path, final_path):
        path.parent.mkdir(parents=True)
        path.write_bytes(b'picture')
    (tmp_path / 'processed_ok.json').write_text(json.dumps({f'Selected/{layer}/{local_name}': {'final_path': str(final_path)}}))
    deleted = []

    class OfflineClient:
        def __init__(self, url):
            assert answer == 'yes', 'Declining must not contact QFieldCloud'

        def login(self, **credentials):
            return {'token': 'offline'}

        def delete_files(self, project_id, glob_patterns, throw_on_error=False):
            assert throw_on_error
            if not remote_present:
                return {remote: []}
            deleted.append((project_id, glob_patterns))
            return {remote: [{'name': remote}]}

    def respond(prompt):
        assert 'Selected' in prompt and '1' in prompt
        if answer is None:
            raise EOFError
        return answer

    monkeypatch.setattr(pictures_finalizer.sdk, 'Client', OfflineClient)
    monkeypatch.setattr('builtins.input', respond)
    monkeypatch.setattr(sys, 'argv', ['finalizer', '--project', 'Selected', '--interactive', '--keep-raw'])
    pictures_finalizer.main()
    assert deleted == ([('Selected', [remote])] if answer == 'yes' and remote_present else [])
    assert raw_path.exists()
    assert json.loads(manifest.read_text()) == (entries[1:] if deleted else entries)


def test_another_projects_final_copy_cannot_authorize_deletion(tmp_path):
    unrelated = tmp_path / 'pictures/Other/layer/image.jpg'
    unrelated.parent.mkdir(parents=True)
    unrelated.write_bytes(b'picture')
    exists, _ = final_picture_exists({'final_path': str(unrelated)}, str(tmp_path), 'Selected', 'layer')
    assert not exists
