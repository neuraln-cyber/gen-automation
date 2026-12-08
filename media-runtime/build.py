"""Verify the explicit media prefix before copying it out of the CPU-only builder."""

import hashlib
import json
import re
import shutil
import sys
from pathlib import Path
from urllib.parse import unquote

PREFIX = Path("/opt/worker-media")
CACHE = Path("/opt/media-build-cache/pkgs")
PACKAGE_URL = re.compile(
    r"https://conda\.anaconda\.org/conda-forge/(?:noarch|linux-64)/"
    r"([a-zA-Z0-9_!.+%-]+\.(?:conda|tar\.bz2))#([0-9a-f]{64})"
)


def pins(lock: Path) -> dict[str, str]:
    lines = [s for s in lock.read_text().splitlines() if s and not s.startswith("#")]
    if not lines or lines.pop(0) != "@EXPLICIT":
        raise ValueError("media lock must be explicit")
    result = {}
    for line in lines:
        match = PACKAGE_URL.fullmatch(line)
        if not match:
            raise ValueError("unexpected media origin or digest")
        filename = unquote(match[1])
        if not re.fullmatch(r"[a-zA-Z0-9_!.+-]+", filename) or filename in result:
            raise ValueError("invalid or duplicate media package")
        result[filename] = match[2]
    return result


def verify(lock: Path) -> None:
    expected = pins(lock)
    records = [json.loads(p.read_bytes()) for p in (PREFIX / "conda-meta").glob("*.json")]
    if len(records) != len(expected) or {r["fn"]: r["sha256"] for r in records} != expected:
        raise ValueError("installed dependency set does not equal the explicit lock")
    archives = {p.name: p for p in CACHE.rglob("*") if p.is_file() and p.name in expected}
    if archives.keys() != expected.keys():
        raise ValueError("downloaded dependency set incomplete")
    for name, archive in archives.items():
        with archive.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != expected[name]:
                raise ValueError("incorrect media archive hash")
        stem = name.removesuffix(".tar.bz2").removesuffix(".conda")
        info = archive.parent / stem / "info"
        notices = info / "licenses"
        if notices.is_dir():
            shutil.copytree(notices, PREFIX / "share/package-notices" / stem)
        if stem.startswith(("ffmpeg-", "av-", "libopencv-", "py-opencv-")):
            shutil.copytree(info / "recipe", PREFIX / "share/media-recipes" / stem)
    shutil.copyfile(lock, PREFIX / "media.explicit")


if __name__ == "__main__":
    verify(Path(sys.argv[1]))
