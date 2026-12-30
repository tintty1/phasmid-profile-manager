"""Run phasmid-profile-gen in a child process.

    python genprofile_driver.py <command> <json arguments>

Profiles come from the ``phasmid-profile-gen`` package. It runs in a child
process with this interpreter, because placing an exit address loads the
timezone polygons and the DB-IP database, which take seconds and hundreds of
megabytes. None of that should stay in the API process between calls.

Commands, each printing one JSON object on stdout:

- ``generate`` {os, seed, gpu?, languages?, timezone? | exit_ip?} -> {"profile": {...}}
- ``locate`` {ip, seed} -> {"location": {...}}
- ``gpus`` {} -> {"gpus": [{os, gpu, renderer, weight}, ...]}: ``weight`` is how
  many captures have the GPU, so how often a draw with no GPU picks it
- ``geoip`` {fallback} -> {"path": "<mmdb>"}: download the pinned DB-IP build if
  missing. DB-IP deletes a build after two months; when the pinned one is gone,
  the newest one it still serves is saved at the path ``fallback`` instead

A failure prints {"error": "..."} and exits 2. Anything else on stderr is a bug.
"""

from __future__ import annotations

import contextlib
import gzip
import io
import json
import shutil
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


def _generate(args: dict[str, Any]) -> dict[str, Any]:
    from phasmid_profile_gen import generate_profile

    profile = generate_profile(
        args["os"],
        args["seed"],
        exit_ip=args.get("exit_ip") or None,
        timezone=None if args.get("exit_ip") else args.get("timezone"),
        languages=args.get("languages") or None,
        gpu=args.get("gpu") or None,
    )
    return {"profile": profile}


def _locate(args: dict[str, Any]) -> dict[str, Any]:
    from phasmid_profile_gen import locate

    found = locate(args["ip"], args["seed"])
    return {
        "location": {
            "ip": found.public_ip,
            "country": found.country,
            "city": found.city,
            "timezone": found.timezone,
            "latitude": found.latitude,
            "longitude": found.longitude,
            "accuracy": found.accuracy,
            "languages": found.languages,
        }
    }


def _gpus(_: dict[str, Any]) -> dict[str, Any]:
    from phasmid_profile_gen import list_gpus

    return {
        "gpus": [
            {"os": g["os"], "gpu": g["gpu"], "renderer": g["renderer"], "weight": g["captures"]}
            for g in list_gpus()
        ]
    }


def _is_gone(error: Exception) -> bool:
    """Whether a download failed because the server no longer has the file."""
    return getattr(error.__cause__, "code", None) == 404


def _served_builds(today: datetime) -> list[str]:
    """The months DB-IP should be serving, newest first: this one and the last."""
    year, month = today.year, today.month
    previous = (year - 1, 12) if month == 1 else (year, month - 1)
    return [f"{y}-{m:02}" for y, m in ((year, month), previous)]


def _geoip(args: dict[str, Any]) -> dict[str, Any]:
    from phasmid_profile_gen import geoip

    try:
        return {"path": str(geoip.fetch())}
    except geoip.GeoipError as exc:
        if not _is_gone(exc):
            raise
        pinned_gone = exc

    pin = geoip.pin()
    dest = Path(args["fallback"])
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent, prefix=".download-") as tmp:
        archive, mmdb = Path(tmp) / "archive.mmdb.gz", Path(tmp) / "unpacked.mmdb"
        for build in _served_builds(datetime.now(UTC)):
            try:
                geoip._download(pin.url.replace(pin.build, build), archive)
            except geoip.GeoipError as exc:
                if not _is_gone(exc):
                    raise
                continue  # early in a month its build may not be out yet
            with gzip.open(archive, "rb") as src, mmdb.open("wb") as out:
                shutil.copyfileobj(src, out, 1 << 20)
            # No published hash to check: this only refuses a file that is not the database.
            geoip._open(mmdb).close()
            mmdb.replace(dest)
            return {"path": str(dest)}
    raise pinned_gone


COMMANDS = {"generate": _generate, "locate": _locate, "gpus": _gpus, "geoip": _geoip}


def main(argv: list[str]) -> int:
    command, raw = argv[1], argv[2] if len(argv) > 2 else "{}"
    try:
        # Keep stdout for the one JSON answer; anything printed along the way
        # (download progress) goes to stderr.
        with contextlib.redirect_stdout(io.StringIO()) as chatter:
            result = COMMANDS[command](json.loads(raw))
        if chatter.getvalue():
            print(chatter.getvalue(), file=sys.stderr, end="")
    except Exception as exc:  # noqa: BLE001 - every failure becomes one JSON answer
        print(json.dumps({"error": f"{type(exc).__name__}: {exc}"}))
        return 2
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
