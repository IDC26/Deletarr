from __future__ import annotations

import os
from pathlib import Path

import pytest

import delete_torrents


class FakeQBittorrentManager:
    def __init__(
        self,
        path_hash: str | None = None,
        name_hash: str | None = None,
        delete_success: bool = True,
    ):
        self.path_hash = path_hash
        self.name_hash = name_hash
        self.delete_success = delete_success
        self.deleted_hashes: list[str] = []

    def get_torrent_hash_for_download_path(self, download_file: Path) -> str | None:
        return self.path_hash

    def get_torrent_hash_by_name(self, torrent_name: str) -> str | None:
        return self.name_hash

    def delete_permanently(self, torrent_hash: str) -> bool:
        self.deleted_hashes.append(torrent_hash)
        return self.delete_success


class FakeClient:
    def __init__(self, url: str):
        self.url = url
        self.logged_in = False
        self.deleted_hashes: list[str] = []

    def login(self, username: str, password: str) -> None:
        self.logged_in = True
        self.username = username
        self.password = password

    def torrents(self) -> list[dict[str, str]]:
        return [
            {
                "hash": "hash-single",
                "name": "A Different Torrent Name",
                "save_path": "/downloads",
                "content_path": "/downloads/movie.mkv",
            },
            {
                "hash": "hash-nested",
                "name": "Nested Torrent",
                "save_path": "/downloads",
            },
        ]

    def get_torrent_files(self, torrent_hash: str) -> list[dict[str, str]]:
        if torrent_hash == "hash-nested":
            return [{"name": "featurettes/movie.mkv"}]
        return []

    def delete_permanently(self, torrent_hash: str) -> None:
        self.deleted_hashes.append(torrent_hash)


class FakeHTTPError(Exception):
    def __init__(self, status_code: int):
        super().__init__(f"HTTP {status_code}")
        self.response = type("Response", (), {"status_code": status_code})()


class ExpiringClient:
    calls = 0
    logins = 0

    def __init__(self, url: str):
        self.url = url

    def login(self, username: str, password: str) -> None:
        ExpiringClient.logins += 1

    def torrents(self) -> list[dict[str, str]]:
        ExpiringClient.calls += 1
        if ExpiringClient.calls == 1:
            raise FakeHTTPError(403)
        return [
            {
                "hash": "hash-season",
                "name": "Season.Pack.Release",
                "save_path": "/downloads",
            }
        ]

    def get_torrent_files(self, torrent_hash: str) -> list[dict[str, str]]:
        return [
            {
                "name": "Season.Pack.Release.E02.1080p.WEB-DL.x264-TEST.mkv"
            }
        ]

    def delete_permanently(self, torrent_hash: str) -> None:
        return None


@pytest.fixture
def settings(tmp_path: Path) -> delete_torrents.Settings:
    library = tmp_path / "library"
    downloads = tmp_path / "downloads"
    mappings = tmp_path / "mappings"
    library.mkdir()
    downloads.mkdir()
    mappings.mkdir()
    return delete_torrents.Settings(
        library_folder=library,
        download_folder=downloads,
        mappings_folder=mappings,
        qbittorrent_host="qbittorrent",
        qbittorrent_port=8080,
        qbittorrent_username="user",
        qbittorrent_password="pass",
    )


def test_settings_require_credentials(tmp_path: Path) -> None:
    environment = {
        "MANAGER_LIBRARY_FOLDER": str(tmp_path),
        "MANAGER_DOWNLOAD_FOLDER": str(tmp_path),
        "MANAGER_MAPPINGS_FOLDER": str(tmp_path / "mappings"),
    }

    with pytest.raises(delete_torrents.ConfigError):
        delete_torrents.Settings.from_env(environment)


def test_mapping_lifecycle(settings: delete_torrents.Settings) -> None:
    library_file = settings.library_folder / "Movie.mkv"
    delete_torrents.write_mapping(settings.mappings_folder, library_file, "abc123")

    assert delete_torrents.read_mapping(settings.mappings_folder, library_file) == "abc123"

    delete_torrents.remove_mapping(settings.mappings_folder, library_file)

    assert delete_torrents.read_mapping(settings.mappings_folder, library_file) is None


def test_handle_create_event_writes_mapping(settings: delete_torrents.Settings) -> None:
    download_dir = settings.download_folder / "Nested Torrent"
    download_dir.mkdir()
    download_file = download_dir / "movie.mkv"
    download_file.write_text("video", encoding="utf-8")

    library_file = settings.library_folder / "movie.mkv"
    os.link(download_file, library_file)

    download_index = delete_torrents.DownloadIndex(settings.download_folder)
    download_index.rebuild()

    qb_manager = FakeQBittorrentManager(path_hash="hash-path")
    delete_torrents.handle_create_event(settings, qb_manager, download_index, library_file)

    assert delete_torrents.read_mapping(settings.mappings_folder, library_file) == "hash-path"


def test_reconcile_existing_mappings_backfills_existing_hardlinks(
    settings: delete_torrents.Settings,
) -> None:
    download_dir = settings.download_folder / "Nested Torrent"
    download_dir.mkdir()
    download_file = download_dir / "movie.mkv"
    download_file.write_text("video", encoding="utf-8")

    library_dir = settings.library_folder / "Movie Folder"
    library_dir.mkdir()
    library_file = library_dir / "movie.mkv"
    os.link(download_file, library_file)

    download_index = delete_torrents.DownloadIndex(settings.download_folder)
    download_index.rebuild()

    qb_manager = FakeQBittorrentManager(path_hash="hash-existing")
    delete_torrents.reconcile_existing_mappings(settings, qb_manager, download_index)

    assert delete_torrents.read_mapping(settings.mappings_folder, library_file) == "hash-existing"


def test_reconcile_existing_mappings_skips_non_hardlinked_files(
    settings: delete_torrents.Settings,
) -> None:
    library_file = settings.library_folder / "movie.mkv"
    library_file.write_text("video", encoding="utf-8")

    download_index = delete_torrents.DownloadIndex(settings.download_folder)
    download_index.rebuild()

    qb_manager = FakeQBittorrentManager(path_hash="hash-should-not-be-used")
    delete_torrents.reconcile_existing_mappings(settings, qb_manager, download_index)

    assert delete_torrents.read_mapping(settings.mappings_folder, library_file) is None


def test_handle_delete_event_keeps_mapping_when_delete_fails(
    settings: delete_torrents.Settings,
) -> None:
    library_file = settings.library_folder / "movie.mkv"
    delete_torrents.write_mapping(settings.mappings_folder, library_file, "hash-delete")

    qb_manager = FakeQBittorrentManager(delete_success=False)
    delete_torrents.handle_delete_event(settings, qb_manager, library_file)

    assert delete_torrents.read_mapping(settings.mappings_folder, library_file) == "hash-delete"
    assert qb_manager.deleted_hashes == ["hash-delete"]


def test_handle_delete_event_removes_mapping_when_delete_succeeds(
    settings: delete_torrents.Settings,
) -> None:
    library_file = settings.library_folder / "movie.mkv"
    delete_torrents.write_mapping(settings.mappings_folder, library_file, "hash-delete")

    qb_manager = FakeQBittorrentManager(delete_success=True)
    delete_torrents.handle_delete_event(settings, qb_manager, library_file)

    assert delete_torrents.read_mapping(settings.mappings_folder, library_file) is None
    assert qb_manager.deleted_hashes == ["hash-delete"]


def test_qb_manager_matches_single_file_content_path(
    settings: delete_torrents.Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(delete_torrents, "QBittorrentClient", FakeClient)
    manager = delete_torrents.QBittorrentManager(settings)

    resolved = manager.get_torrent_hash_for_download_path(Path("/downloads/movie.mkv"))

    assert resolved == "hash-single"


def test_qb_manager_matches_nested_file_via_torrent_listing(
    settings: delete_torrents.Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(delete_torrents, "QBittorrentClient", FakeClient)
    manager = delete_torrents.QBittorrentManager(settings)

    resolved = manager.get_torrent_hash_for_download_path(Path("/downloads/featurettes/movie.mkv"))

    assert resolved == "hash-nested"


def test_qb_manager_reauthenticates_after_403(
    settings: delete_torrents.Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ExpiringClient.calls = 0
    ExpiringClient.logins = 0
    monkeypatch.setattr(delete_torrents, "QBittorrentClient", ExpiringClient)
    manager = delete_torrents.QBittorrentManager(settings)

    resolved = manager.get_torrent_hash_for_download_path(
        Path("/downloads/Season.Pack.Release.E02.1080p.WEB-DL.x264-TEST.mkv")
    )

    assert resolved == "hash-season"
    assert ExpiringClient.logins == 2
