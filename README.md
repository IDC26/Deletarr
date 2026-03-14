# delete-torrents-worker

`delete_torrents.py` is a Linux-only background worker that watches a media library for hardlinked video files. When a tracked library file is deleted, it resolves the originating qBittorrent torrent and deletes the torrent payload permanently.

## Features

- validates configuration at startup
- supports existing hardlinked library files by reconciling mappings on startup
- uses inode matching instead of shelling out to external `find`
- resolves torrents from qBittorrent metadata and file listings
- ships with tests, CI, and Docker support

## Requirements

- Linux with inotify support
- qBittorrent Web UI enabled and reachable from the worker
- hardlinks between the download folder and the watched library folder
- Python 3.11+

## Configuration

The worker reads these environment variables:

| Variable | Required | Default | Purpose |
| --- | --- | --- | --- |
| `MANAGER_LIBRARY_FOLDER` | no | `/media/libraries/movies` | Library tree to watch |
| `MANAGER_DOWNLOAD_FOLDER` | no | `/media/torrents/movies` | Download tree used for inode matching |
| `MANAGER_MAPPINGS_FOLDER` | no | `/mappings` | Mapping store between library paths and torrent hashes |
| `MANAGER_TORRENT_HOST` | no | `qbittorrent` | qBittorrent host |
| `MANAGER_TORRENT_PORT` | no | `8080` | qBittorrent Web UI port |
| `MANAGER_TORRENT_USER` | yes | none | qBittorrent username |
| `MANAGER_TORRENT_PASS` | yes | none | qBittorrent password |
| `MANAGER_TORRENT_CACHE_TTL` | no | `30` | Torrent metadata cache TTL in seconds |
| `MANAGER_HARDLINK_RETRIES` | no | `3` | Retries while waiting for a new file to become a hardlink |
| `MANAGER_HARDLINK_RETRY_DELAY` | no | `0.2` | Delay between hardlink retries in seconds |
| `MANAGER_VIDEO_EXTENSIONS` | no | `.mkv,.mp4,.avi,.mov,.m4v,.wmv` | Comma-separated file extensions to track |
| `MANAGER_LOG_LEVEL` | no | `INFO` | Standard Python log level |

Copy [`.env.example`](./.env.example) to `.env` and fill in your values.

## Local development

Install with development tools:

```bash
python3 -m pip install -e .[dev]
```

Run checks:

```bash
python3 -m pytest
python3 -m ruff check .
python3 -m mypy .
```

Run the worker:

```bash
MANAGER_TORRENT_USER=your_user \
MANAGER_TORRENT_PASS=your_pass \
python3 delete_torrents.py
```

## Docker

The included `docker-compose.yml` defines two example workers:

- `delete-torrents-movies`
- `delete-torrents-tv`

Update the host-side bind mounts in `docker-compose.yml` to match your own media and torrent paths before starting it.

Then run:

```bash
docker compose up --build -d
```

The worker exposes no HTTP port, so the container only needs filesystem access and connectivity to the qBittorrent Web UI.
