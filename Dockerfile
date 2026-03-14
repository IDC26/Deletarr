FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

RUN useradd --create-home --home-dir /home/appuser --shell /usr/sbin/nologin appuser

COPY pyproject.toml README.md delete_torrents.py ./

RUN python -m pip install --no-cache-dir --upgrade pip \
    && python -m pip install --no-cache-dir .

USER appuser

ENTRYPOINT ["delete-torrents"]
