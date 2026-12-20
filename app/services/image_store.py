import logging
import os
import re
import time
import uuid
from pathlib import Path

logger = logging.getLogger(__name__)

IMAGE_TTL_SECONDS = 6 * 60 * 60
_IMAGE_REF_PATTERN = re.compile(r"^[0-9a-f]{32}$")


class OrbitImageStore:
    def __init__(self, directory: str | Path | None = None) -> None:
        self.directory = Path(
            directory or os.getenv("IMAGE_STORAGE_DIR", ".cache/orbit-images")
        )

    def save(self, image_bytes: bytes) -> str:
        self.directory.mkdir(parents=True, exist_ok=True)
        image_ref = uuid.uuid4().hex
        image_path = self.directory / f"{image_ref}.jpg"
        temporary_path = self.directory / f".{image_ref}.tmp"
        temporary_path.write_bytes(image_bytes)
        temporary_path.replace(image_path)
        return image_ref

    def load(self, image_ref: str) -> bytes | None:
        if not _IMAGE_REF_PATTERN.fullmatch(image_ref):
            logger.warning("Ignoring invalid Orbit image reference")
            return None

        try:
            return (self.directory / f"{image_ref}.jpg").read_bytes()
        except FileNotFoundError:
            return None

    def delete(self, image_ref: str) -> None:
        if not _IMAGE_REF_PATTERN.fullmatch(image_ref):
            return

        try:
            (self.directory / f"{image_ref}.jpg").unlink()
        except FileNotFoundError:
            return

    def cleanup_expired(self, now: float | None = None) -> int:
        if not self.directory.exists():
            return 0

        cutoff = (time.time() if now is None else now) - IMAGE_TTL_SECONDS
        removed = 0
        for path in self.directory.iterdir():
            if path.suffix not in {".jpg", ".tmp"} or not path.is_file():
                continue
            try:
                is_expired = path.stat().st_mtime < cutoff
            except FileNotFoundError:
                continue
            if is_expired:
                try:
                    path.unlink()
                except FileNotFoundError:
                    continue
                removed += 1

        return removed


orbit_image_store = OrbitImageStore()
