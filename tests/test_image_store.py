import os
from pathlib import Path

from app.services.image_store import IMAGE_TTL_SECONDS, OrbitImageStore


def test_image_store_uses_unambiguous_references_and_rejects_paths(tmp_path):
    store = OrbitImageStore(tmp_path)
    image_ref = store.save(b"jpeg")

    assert len(image_ref) == 32
    assert store.load(image_ref) == b"jpeg"
    assert store.load("../outside") is None


def test_image_store_removes_only_files_older_than_ttl(tmp_path):
    store = OrbitImageStore(tmp_path)
    expired = Path(store.directory) / "expired.jpg"
    recent = Path(store.directory) / "recent.jpg"
    ignored = Path(store.directory) / "notes.txt"
    now = 10_000 + IMAGE_TTL_SECONDS + 1
    for path in (expired, recent, ignored):
        path.write_bytes(b"data")
    os.utime(expired, (100, 100))
    os.utime(recent, (now - 100, now - 100))
    os.utime(ignored, (100, 100))

    removed = store.cleanup_expired(now=now)

    assert removed == 1
    assert not expired.exists()
    assert recent.exists()
    assert ignored.exists()
