#!/usr/bin/env python3

from __future__ import annotations

import errno
import hashlib
import logging
import os
import time
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, TypeVar

try:
    import inotify.adapters
    import inotify.constants
except ImportError:  # pragma: no cover - exercised in environments without Linux deps.
    inotify = None

try:
    from qbittorrent import Client as QBittorrentClient
except ImportError:  # pragma: no cover - exercised in environments without runtime deps.
    QBittorrentClient = None


logger = logging.getLogger("delete_torrents")

DEFAULT_VIDEO_EXTENSIONS = (".mkv", ".mp4", ".avi", ".mov", ".m4v", ".wmv")
T = TypeVar("T")


class ConfigError(RuntimeError):
    pass


class DependencyError(RuntimeError):
    pass


class TorrentManagerProtocol(Protocol):
    def get_torrent_hash_for_download_path(self, download_file: Path) -> str | None: ...

    def get_torrent_hash_by_name(self, torrent_name: str) -> str | None: ...

    def delete_permanently(self, torrent_hash: str) -> bool: ...


class QBClientProtocol(Protocol):
    def torrents(self) -> Sequence[Mapping[str, object]]: ...

    def delete_permanently(self, torrent_hash: str) -> object: ...


@dataclass(frozen=True)
class Settings:
    library_folder: Path
    download_folder: Path
    mappings_folder: Path
    qbittorrent_host: str
    qbittorrent_port: int
    qbittorrent_username: str
    qbittorrent_password: str
    torrent_cache_ttl_seconds: int = 30
    hardlink_retries: int = 3
    hardlink_retry_delay_seconds: float = 0.2
    log_level: str = "INFO"
    video_extensions: frozenset[str] = frozenset(DEFAULT_VIDEO_EXTENSIONS)

    @classmethod
    def from_env(cls, environ: Mapping[str, str]) -> Settings:
        username = environ.get("MANAGER_TORRENT_USER", "").strip()
        password = environ.get("MANAGER_TORRENT_PASS", "").strip()
        if not username or not password:
            raise ConfigError(
                "MANAGER_TORRENT_USER and MANAGER_TORRENT_PASS must be set; "
                "refusing to start with insecure defaults."
            )

        raw_extensions = environ.get("MANAGER_VIDEO_EXTENSIONS", "")
        extensions = (
            cls._parse_extensions(raw_extensions)
            if raw_extensions
            else DEFAULT_VIDEO_EXTENSIONS
        )

        return cls(
            library_folder=Path(environ.get("MANAGER_LIBRARY_FOLDER", "/media/libraries/movies")),
            download_folder=Path(environ.get("MANAGER_DOWNLOAD_FOLDER", "/media/torrents/movies")),
            mappings_folder=Path(environ.get("MANAGER_MAPPINGS_FOLDER", "/mappings")),
            qbittorrent_host=(
                environ.get("MANAGER_TORRENT_HOST", "qbittorrent").strip() or "qbittorrent"
            ),
            qbittorrent_port=cls._parse_positive_int(
                environ.get("MANAGER_TORRENT_PORT", "8080"), "MANAGER_TORRENT_PORT"
            ),
            qbittorrent_username=username,
            qbittorrent_password=password,
            torrent_cache_ttl_seconds=cls._parse_non_negative_int(
                environ.get("MANAGER_TORRENT_CACHE_TTL", "30"), "MANAGER_TORRENT_CACHE_TTL"
            ),
            hardlink_retries=cls._parse_non_negative_int(
                environ.get("MANAGER_HARDLINK_RETRIES", "3"), "MANAGER_HARDLINK_RETRIES"
            ),
            hardlink_retry_delay_seconds=cls._parse_non_negative_float(
                environ.get("MANAGER_HARDLINK_RETRY_DELAY", "0.2"),
                "MANAGER_HARDLINK_RETRY_DELAY",
            ),
            log_level=environ.get("MANAGER_LOG_LEVEL", "INFO").upper(),
            video_extensions=frozenset(extensions),
        )

    @staticmethod
    def _parse_extensions(value: str) -> Sequence[str]:
        parsed = []
        for item in value.split(","):
            cleaned = item.strip().lower()
            if not cleaned:
                continue
            parsed.append(cleaned if cleaned.startswith(".") else f".{cleaned}")

        if not parsed:
            raise ConfigError("MANAGER_VIDEO_EXTENSIONS must contain at least one extension")
        return tuple(parsed)

    @staticmethod
    def _parse_positive_int(value: str, name: str) -> int:
        parsed = Settings._parse_non_negative_int(value, name)
        if parsed <= 0:
            raise ConfigError(f"{name} must be greater than zero")
        return parsed

    @staticmethod
    def _parse_non_negative_int(value: str, name: str) -> int:
        try:
            parsed = int(value)
        except ValueError as exc:
            raise ConfigError(f"{name} must be an integer") from exc
        if parsed < 0:
            raise ConfigError(f"{name} must be non-negative")
        return parsed

    @staticmethod
    def _parse_non_negative_float(value: str, name: str) -> float:
        try:
            parsed = float(value)
        except ValueError as exc:
            raise ConfigError(f"{name} must be a number") from exc
        if parsed < 0:
            raise ConfigError(f"{name} must be non-negative")
        return parsed

    def ensure_runtime_paths(self) -> None:
        for label, path in (
            ("MANAGER_LIBRARY_FOLDER", self.library_folder),
            ("MANAGER_DOWNLOAD_FOLDER", self.download_folder),
        ):
            if not path.exists():
                raise ConfigError(f"{label} does not exist: {path}")
            if not path.is_dir():
                raise ConfigError(f"{label} is not a directory: {path}")

        self.mappings_folder.mkdir(parents=True, exist_ok=True)
        if not self.mappings_folder.is_dir():
            raise ConfigError(f"MANAGER_MAPPINGS_FOLDER is not a directory: {self.mappings_folder}")

    def qbittorrent_url(self) -> str:
        return f"http://{self.qbittorrent_host}:{self.qbittorrent_port}"


@dataclass(frozen=True)
class TorrentRecord:
    torrent_hash: str
    name: str
    save_path: Path | None
    content_path: Path | None

    def candidate_roots(self) -> Iterable[Path]:
        if self.content_path is not None:
            yield self.content_path

        if self.save_path is not None:
            yield self.save_path / self.name


def configure_logging(level_name: str) -> None:
    level = getattr(logging, level_name.upper(), None)
    if not isinstance(level, int):
        raise ConfigError(f"Invalid MANAGER_LOG_LEVEL value: {level_name}")

    logging.basicConfig(level=level, format="%(asctime)s %(levelname)s %(name)s %(message)s")


class DownloadIndex:
    def __init__(self, download_folder: Path) -> None:
        self.download_folder = download_folder
        self._inode_to_paths: dict[int, list[Path]] = {}

    def rebuild(self) -> None:
        inode_to_paths: dict[int, list[Path]] = {}
        for root, _, files in os.walk(self.download_folder):
            root_path = Path(root)
            for name in files:
                candidate = root_path / name
                try:
                    inode = candidate.stat().st_ino
                except OSError:
                    continue
                inode_to_paths.setdefault(inode, []).append(candidate)

        self._inode_to_paths = inode_to_paths
        logger.info("Indexed %d download inodes from %s", len(inode_to_paths), self.download_folder)

    def find_path_by_inode(self, inode: int) -> Path | None:
        for candidate in self._inode_to_paths.get(inode, []):
            try:
                if candidate.exists() and candidate.stat().st_ino == inode:
                    return candidate
            except OSError:
                continue

        logger.info("Download inode %s not found in cache; rebuilding index", inode)
        self.rebuild()
        for candidate in self._inode_to_paths.get(inode, []):
            try:
                if candidate.exists() and candidate.stat().st_ino == inode:
                    return candidate
            except OSError:
                continue
        return None


class QBittorrentManager:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._client: QBClientProtocol | None = None
        self._torrent_records: list[TorrentRecord] = []
        self._torrent_name_to_hash: dict[str, str] = {}
        self._last_refresh = 0.0

    def _connect(self) -> QBClientProtocol:
        if QBittorrentClient is None:
            raise DependencyError("python-qbittorrent is not installed")

        if self._client is None:
            client = QBittorrentClient(self.settings.qbittorrent_url())
            client.login(self.settings.qbittorrent_username, self.settings.qbittorrent_password)
            self._client = client
        if self._client is None:
            raise DependencyError("Failed to initialize qBittorrent client")
        return self._client

    def _reset_client(self) -> None:
        self._client = None

    @staticmethod
    def _is_auth_error(exc: Exception) -> bool:
        response = getattr(exc, "response", None)
        return getattr(response, "status_code", None) in {401, 403}

    def _call_with_reauth(
        self,
        operation: Callable[[QBClientProtocol], T],
        description: str,
    ) -> T:
        try:
            return operation(self._connect())
        except Exception as exc:
            if not self._is_auth_error(exc):
                raise

            logger.warning(
                "qBittorrent session expired during %s; reconnecting and retrying once",
                description,
            )
            self._reset_client()
            return operation(self._connect())

    def verify_connection(self) -> None:
        self.refresh_torrent_cache(force=True)

    def refresh_torrent_cache(self, force: bool = False) -> None:
        now = time.time()
        if not force and (now - self._last_refresh) < self.settings.torrent_cache_ttl_seconds:
            return

        torrents = self._call_with_reauth(
            lambda client: client.torrents(),
            "torrent cache refresh",
        )

        records: list[TorrentRecord] = []
        name_to_hash: dict[str, str] = {}
        for torrent in torrents:
            torrent_hash = self._extract_string(torrent, "hash")
            name = self._extract_string(torrent, "name")
            if not torrent_hash or not name:
                continue

            record = TorrentRecord(
                torrent_hash=torrent_hash,
                name=name,
                save_path=self._extract_path(torrent, "save_path"),
                content_path=self._extract_path(torrent, "content_path"),
            )
            records.append(record)
            name_to_hash[name] = torrent_hash

        self._torrent_records = records
        self._torrent_name_to_hash = name_to_hash
        self._last_refresh = now
        logger.info("Refreshed qBittorrent cache with %d torrents", len(records))

    @staticmethod
    def _extract_string(item: Mapping[str, object], key: str) -> str | None:
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        return None

    @staticmethod
    def _extract_path(item: Mapping[str, object], key: str) -> Path | None:
        value = QBittorrentManager._extract_string(item, key)
        if value:
            return Path(value)
        return None

    def get_torrent_hash_by_name(self, torrent_name: str) -> str | None:
        try:
            self.refresh_torrent_cache()
            torrent_hash = self._torrent_name_to_hash.get(torrent_name)
            if torrent_hash:
                return torrent_hash

            self.refresh_torrent_cache(force=True)
            return self._torrent_name_to_hash.get(torrent_name)
        except Exception:
            logger.exception("Failed to resolve torrent hash for name: %s", torrent_name)
            return None

    def get_torrent_hash_for_download_path(self, download_file: Path) -> str | None:
        try:
            return self._get_torrent_hash_for_download_path(download_file)
        except Exception:
            logger.exception("Failed to resolve torrent hash for download path: %s", download_file)
            return None

    def _get_torrent_hash_for_download_path(self, download_file: Path) -> str | None:
        self.refresh_torrent_cache()
        resolved = self._match_cached_torrent(download_file)
        if resolved:
            return resolved

        self.refresh_torrent_cache(force=True)
        resolved = self._match_cached_torrent(download_file)
        if resolved:
            return resolved

        return self._match_via_torrent_files(download_file)

    def _match_cached_torrent(self, download_file: Path) -> str | None:
        best_match: tuple[int, str] | None = None
        for record in self._torrent_records:
            for root in record.candidate_roots():
                if self._path_matches_root(download_file, root):
                    root_length = len(root.parts)
                    if best_match is None or root_length > best_match[0]:
                        best_match = (root_length, record.torrent_hash)
        return best_match[1] if best_match else None

    @staticmethod
    def _path_matches_root(path: Path, root: Path) -> bool:
        try:
            path.relative_to(root)
            return True
        except ValueError:
            return path == root

    def _match_via_torrent_files(self, download_file: Path) -> str | None:
        for record in self._torrent_records:
            if record.save_path is None:
                continue
            for relative_path in self._iter_torrent_file_paths(record.torrent_hash):
                candidate = record.save_path / relative_path
                if candidate == download_file:
                    return record.torrent_hash
        return None

    def _fetch_torrent_files(self, torrent_hash: str) -> Sequence[Mapping[str, object]]:
        def fetch_from_client(client: QBClientProtocol) -> Sequence[Mapping[str, object]]:
            for method_name in ("get_torrent_files", "torrent_files", "files"):
                method = getattr(client, method_name, None)
                if not callable(method):
                    continue

                for kwargs in ({"torrent_hash": torrent_hash}, {"hash": torrent_hash}, {}):
                    try:
                        result = method(**kwargs) if kwargs else method(torrent_hash)
                        if isinstance(result, Sequence):
                            return result
                        return ()
                    except TypeError:
                        continue
                continue

            return ()

        result = self._call_with_reauth(
            fetch_from_client,
            f"torrent file lookup for {torrent_hash}",
        )
        return result if isinstance(result, Sequence) else ()

    def _iter_torrent_file_paths(self, torrent_hash: str) -> Iterator[Path]:
        try:
            result = self._fetch_torrent_files(torrent_hash)
        except Exception:
            logger.exception("Failed to fetch torrent files for hash: %s", torrent_hash)
            return

        for file_info in result:
            if isinstance(file_info, Mapping):
                path_value = file_info.get("name") or file_info.get("path")
                if isinstance(path_value, str) and path_value:
                    yield Path(path_value)

    def delete_permanently(self, torrent_hash: str) -> bool:
        try:
            self._call_with_reauth(
                lambda client: client.delete_permanently(torrent_hash),
                f"torrent deletion for {torrent_hash}",
            )
            logger.info("Deleted torrent permanently: %s", torrent_hash)
            self.refresh_torrent_cache(force=True)
            return True
        except Exception:
            logger.exception("Failed to delete torrent: %s", torrent_hash)
            return False


def is_video_file(path: Path, video_extensions: Collection[str]) -> bool:
    return path.suffix.lower() in video_extensions


def wait_for_hardlink(path: Path, retries: int, delay_seconds: float) -> os.stat_result | None:
    for attempt in range(retries + 1):
        try:
            stat_result = path.stat()
        except OSError:
            stat_result = None

        if stat_result is not None and stat_result.st_nlink > 1:
            return stat_result

        if attempt < retries:
            time.sleep(delay_seconds)

    return None


def mapping_key_for_path(path: Path) -> str:
    digest = hashlib.sha256(str(path).encode("utf-8")).hexdigest()
    return digest


def mapping_file_for_library_path(mappings_folder: Path, path: Path) -> Path:
    return mappings_folder / mapping_key_for_path(path)


def write_mapping(mappings_folder: Path, path: Path, torrent_hash: str) -> None:
    mappings_folder.mkdir(parents=True, exist_ok=True)
    mapping_path = mapping_file_for_library_path(mappings_folder, path)
    mapping_path.write_text(torrent_hash + "\n", encoding="utf-8")
    logger.info("Wrote mapping for %s -> %s", path, torrent_hash)


def read_mapping(mappings_folder: Path, path: Path) -> str | None:
    mapping_path = mapping_file_for_library_path(mappings_folder, path)
    if not mapping_path.exists():
        return None

    try:
        return mapping_path.read_text(encoding="utf-8").strip() or None
    except OSError:
        logger.exception("Failed to read mapping file: %s", mapping_path)
        return None


def remove_mapping(mappings_folder: Path, path: Path) -> None:
    mapping_path = mapping_file_for_library_path(mappings_folder, path)
    try:
        mapping_path.unlink()
        logger.info("Removed mapping file: %s", mapping_path)
    except FileNotFoundError:
        logger.warning("Mapping file already missing: %s", mapping_path)
    except OSError as exc:
        if exc.errno == errno.ENOENT:
            logger.warning("Mapping file already missing: %s", mapping_path)
        else:
            raise


def torrent_name_from_download_match(download_file: Path) -> str | None:
    parent = download_file.parent.name
    return parent or None


def iter_video_files(root: Path, video_extensions: Collection[str]) -> Iterator[Path]:
    for current_root, _, files in os.walk(root):
        current_root_path = Path(current_root)
        for name in files:
            candidate = current_root_path / name
            if is_video_file(candidate, video_extensions):
                yield candidate


def reconcile_existing_mappings(
    settings: Settings,
    qb_manager: TorrentManagerProtocol,
    download_index: DownloadIndex,
) -> None:
    created_mappings = 0
    skipped_existing = 0
    unmatched_files = 0

    for library_file in iter_video_files(settings.library_folder, settings.video_extensions):
        if read_mapping(settings.mappings_folder, library_file):
            skipped_existing += 1
            continue

        try:
            stat_result = library_file.stat()
        except OSError:
            logger.exception(
                "Failed to stat existing library file during reconciliation: %s",
                library_file,
            )
            unmatched_files += 1
            continue

        if stat_result.st_nlink <= 1:
            logger.debug(
                "Skipping existing non-hardlinked file during reconciliation: %s",
                library_file,
            )
            unmatched_files += 1
            continue

        matching_file = download_index.find_path_by_inode(stat_result.st_ino)
        if matching_file is None:
            logger.warning(
                "Could not find download match for existing library file during reconciliation: %s",
                library_file,
            )
            unmatched_files += 1
            continue

        torrent_hash = qb_manager.get_torrent_hash_for_download_path(matching_file)
        if not torrent_hash:
            torrent_name = torrent_name_from_download_match(matching_file)
            if torrent_name:
                torrent_hash = qb_manager.get_torrent_hash_by_name(torrent_name)

        if not torrent_hash:
            logger.warning(
                (
                    "Could not resolve torrent hash for existing "
                    "library file during reconciliation: %s"
                ),
                library_file,
            )
            unmatched_files += 1
            continue

        write_mapping(settings.mappings_folder, library_file, torrent_hash)
        created_mappings += 1

    logger.info(
        (
            "Reconciled existing library files: created=%d "
            "existing=%d unmatched=%d"
        ),
        created_mappings,
        skipped_existing,
        unmatched_files,
    )


def handle_create_event(
    settings: Settings,
    qb_manager: TorrentManagerProtocol,
    download_index: DownloadIndex,
    event_file: Path,
) -> None:
    if not is_video_file(event_file, settings.video_extensions):
        logger.debug("Ignoring non-video create event: %s", event_file)
        return

    stat_result = wait_for_hardlink(
        event_file,
        retries=settings.hardlink_retries,
        delay_seconds=settings.hardlink_retry_delay_seconds,
    )
    if stat_result is None:
        logger.warning("File is missing or never became a hardlink: %s", event_file)
        return

    matching_file = download_index.find_path_by_inode(stat_result.st_ino)
    if matching_file is None:
        logger.warning("No matching inode in download folder for: %s", event_file)
        return

    logger.info("Matched library file %s to download file %s", event_file, matching_file)

    torrent_hash = qb_manager.get_torrent_hash_for_download_path(matching_file)
    if not torrent_hash:
        torrent_name = torrent_name_from_download_match(matching_file)
        if torrent_name:
            logger.warning(
                "Falling back to legacy torrent-name lookup for %s via inferred name %s",
                matching_file,
                torrent_name,
            )
            torrent_hash = qb_manager.get_torrent_hash_by_name(torrent_name)

    if not torrent_hash:
        logger.warning("Could not find torrent hash for matched file: %s", matching_file)
        return

    write_mapping(settings.mappings_folder, event_file, torrent_hash)


def handle_delete_event(
    settings: Settings,
    qb_manager: TorrentManagerProtocol,
    event_file: Path,
) -> None:
    if not is_video_file(event_file, settings.video_extensions):
        logger.debug("Ignoring non-video delete event: %s", event_file)
        return

    torrent_hash = read_mapping(settings.mappings_folder, event_file)
    if not torrent_hash:
        logger.warning("No mapping found for deleted file: %s", event_file)
        return

    deleted = qb_manager.delete_permanently(torrent_hash)
    if deleted:
        remove_mapping(settings.mappings_folder, event_file)
    else:
        logger.warning("Torrent deletion failed for %s; keeping mapping", event_file)


def build_inotify_watcher(settings: Settings) -> Any:
    if inotify is None:
        raise DependencyError(
            "inotify is not installed; this worker only runs on Linux with inotify support"
        )

    return inotify.adapters.InotifyTree(
        str(settings.library_folder),
        mask=(
            inotify.constants.IN_CREATE
            | inotify.constants.IN_DELETE
            | inotify.constants.IN_MOVED_TO
            | inotify.constants.IN_MOVED_FROM
        ),
    )


def process_event(
    settings: Settings,
    qb_manager: QBittorrentManager,
    download_index: DownloadIndex,
    event_types: Sequence[str],
    event_path: str,
    event_file: str,
) -> None:
    full_path = Path(event_path) / event_file

    if "IN_CREATE" in event_types or "IN_MOVED_TO" in event_types:
        logger.info("Handling create-like event: %s", full_path)
        handle_create_event(settings, qb_manager, download_index, full_path)
    elif "IN_DELETE" in event_types or "IN_MOVED_FROM" in event_types:
        logger.info("Handling delete-like event: %s", full_path)
        handle_delete_event(settings, qb_manager, full_path)


def main() -> None:
    settings = Settings.from_env(os.environ)
    configure_logging(settings.log_level)
    settings.ensure_runtime_paths()

    logger.info("Watching library folder: %s", settings.library_folder)
    logger.info("Download folder: %s", settings.download_folder)
    logger.info("Mappings folder: %s", settings.mappings_folder)
    logger.info("Using qBittorrent endpoint: %s", settings.qbittorrent_url())
    logger.info("Video extensions: %s", ", ".join(sorted(settings.video_extensions)))

    qb_manager = QBittorrentManager(settings)
    qb_manager.verify_connection()

    download_index = DownloadIndex(settings.download_folder)
    download_index.rebuild()
    reconcile_existing_mappings(settings, qb_manager, download_index)

    watcher = build_inotify_watcher(settings)

    try:
        for event in watcher.event_gen(yield_nones=False):
            _, event_types, event_path, event_file = event
            try:
                process_event(
                    settings=settings,
                    qb_manager=qb_manager,
                    download_index=download_index,
                    event_types=event_types,
                    event_path=event_path,
                    event_file=event_file,
                )
            except Exception:
                logger.exception(
                    "Unhandled error while processing event for: %s/%s",
                    event_path,
                    event_file,
                )
    except KeyboardInterrupt:
        logger.info("Exiting on KeyboardInterrupt")


if __name__ == "__main__":
    main()
