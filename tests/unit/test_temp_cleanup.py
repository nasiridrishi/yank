import os
import time

from yank import config


def test_cleanup_removes_old_transfers_and_image_spool_files_only(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "TEMP_DIR", tmp_path)
    (tmp_path / "recv_1").mkdir()
    (tmp_path / "recv_1" / "a.txt").write_text("a")
    for name in ("clipboard_image_old.png", "clipboard_image_new.png", "clipboard-sync.log"):
        (tmp_path / name).write_text("x")
    old = time.time() - (config.TEMP_FILE_MAX_AGE_HOURS + 1) * 3600
    for name in ("recv_1", "clipboard_image_old.png", "clipboard-sync.log"):
        os.utime(tmp_path / name, (old, old))

    config.cleanup_old_temp_files()

    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "clipboard-sync.log",
        "clipboard_image_new.png",
    ]
