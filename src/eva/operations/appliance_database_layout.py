"""Persist the appliance's verified PostgreSQL layout across wizard re-applies."""

import re
import stat
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class DatabaseLayout:
    image: str
    server_mount: str
    memory_mount: str
    memory_start: tuple[str, ...]
    volumes: tuple[str, ...]


def database_layout(root: Path, legacy_image: str) -> DatabaseLayout:
    # Never point PG18 at a PG16 data directory, or fall back to the stale
    # pair of databases if one of the files from the cut-over disappears.
    marker = root / "shared-postgres-18"
    url = root / "secrets" / "hindsight-database-url"
    compose = root / "docker-compose.appliance.yml"
    for path in (marker, url):
        if path.is_symlink():
            raise ValueError("Unsafe local database layout")
    if not marker.exists() and not url.exists():
        if compose.is_file() and "eva2-local-pg18" in compose.read_text(
            encoding="utf-8"
        ):
            raise ValueError("Missing shared database configuration")
        return DatabaseLayout(
            legacy_image,
            "eva2-local-postgres:/var/lib/postgresql/data",
            "eva2-local-hindsight:/home/hindsight/.pg0",
            ('    command: ["hindsight-api"]',),
            (
                "  eva2-local-postgres:",
                "    name: eva2-local-postgres",
                "  eva2-local-hindsight:",
                "    name: eva2-local-hindsight",
            ),
        )
    # A previous PG18 conversion alone says nothing about the installed
    # extension. The new image must exist and the SQL migration must have run.
    images = {
        "eva2-local-pg18": "eva-postgres:18.7-vector0.8.5",
        "eva2-local-pg18 vector=1.0.0": "eva-postgres:18.7-vector1.0.0",
    }
    installed = marker.read_text(encoding="ascii").strip() if marker.is_file() else ""
    if (
        installed not in images
        or not url.is_file()
        or stat.S_IMODE(url.stat().st_mode) != 0o600
        or not re.fullmatch(
            r"postgresql://hindsight:[0-9a-f]{64}@postgres:5432/hindsight\n?",
            url.read_text(encoding="ascii"),
        )
    ):
        raise ValueError("Incomplete shared database configuration")
    if (installed == "eva2-local-pg18" and compose.is_file()
            and "eva-postgres:18.7-vector1.0.0" in compose.read_text(encoding="utf-8")):
        raise ValueError("Shared database version marker is stale")
    return DatabaseLayout(
        images[installed],
        "eva2-local-pg18:/var/lib/postgresql",
        f"{url}:/run/secrets/hindsight_url:ro",
        (
            "    depends_on:",
            "      postgres:",
            "        condition: service_healthy",
            "    command:",
            "      - /bin/sh",
            "      - -ec",
            "      - |",
            '        export HINDSIGHT_API_DATABASE_URL="$$(cat /run/secrets/hindsight_url)"',
            '        test -n "$$HINDSIGHT_API_DATABASE_URL"',
            "        exec hindsight-api",
        ),
        ("  eva2-local-pg18:", "    name: eva2-local-pg18", "    external: true"),
    )
