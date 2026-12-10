"""
Tests for how copied folders travel: relative paths on the wire, where received
files land, what goes back on the clipboard, and how the sender maps announced
files back to disk.

Copying a folder on Windows used to arrive flattened, because the sender wrote
relative paths with backslashes and the receiver only rebuilt folders for '/'.
"""
from pathlib import Path

import pytest

from yank.common.chunked_transfer import create_file_metadata
from yank.common.file_registry import FileRegistry
from yank.common.protocol import (
    FileInfo,
    pack_files,
    received_file_path,
    top_level_entries,
    unpack_files,
)


def make_tree(root: Path) -> Path:
    folder = root / "Project Files"
    (folder / "sub dir" / "deeper").mkdir(parents=True)
    (folder / "readme.txt").write_text("top")
    (folder / "sub dir" / "notes.md").write_text("nested")
    (folder / "sub dir" / "deeper" / "data.bin").write_bytes(bytes(range(256)))
    (folder / "sub dir" / "readme.txt").write_text("same name, different folder")
    return folder


def info(relative_path, name="x.txt"):
    return FileInfo(name=name, size=0, checksum="", relative_path=relative_path)


class TestReceivedFilePath:
    @pytest.mark.parametrize("rel", [
        "Project Files/sub dir/notes.md",
        "Project Files\\sub dir\\notes.md",
    ])
    def test_both_separators_rebuild_the_folder(self, tmp_path, rel):
        dest = received_file_path(tmp_path, info(rel, "notes.md"))
        assert dest == tmp_path / "Project Files" / "sub dir" / "notes.md"

    def test_plain_name(self, tmp_path):
        assert received_file_path(tmp_path, info("a.txt", "a.txt")) == tmp_path / "a.txt"

    @pytest.mark.parametrize("rel", [
        "../../etc/passwd",
        "..\\..\\Windows\\evil.dll",
        "/etc/passwd",
        "C:\\Windows\\evil.dll",
        "sub/../../../escape.txt",
    ])
    def test_peer_paths_cannot_leave_the_destination(self, tmp_path, rel):
        dest = received_file_path(tmp_path, info(rel, "evil"))
        assert tmp_path.resolve() in dest.resolve().parents

    def test_degenerate_path_falls_back_to_the_name(self, tmp_path):
        assert received_file_path(tmp_path, info("../..", "ok.txt")) == tmp_path / "ok.txt"


class TestTopLevelEntries:
    def test_folder_contents_collapse_to_the_folder(self, tmp_path):
        paths = [tmp_path / "F" / "a.txt", tmp_path / "F" / "sub" / "b.txt", tmp_path / "c.txt"]
        assert top_level_entries(tmp_path, paths) == [tmp_path / "F", tmp_path / "c.txt"]


class TestSmallTransferKeepsFolders:
    def test_relative_paths_use_forward_slashes(self, tmp_path):
        metadata, _ = pack_files([make_tree(tmp_path / "src")])
        for f in metadata.files:
            assert "\\" not in f.relative_path
            assert f.relative_path.startswith("Project Files/")

    def test_round_trip_preserves_the_tree(self, tmp_path):
        folder = make_tree(tmp_path / "src")
        metadata, data = pack_files([folder])
        extracted = unpack_files(metadata, data, tmp_path / "dst")

        received = tmp_path / "dst" / "Project Files"
        for src in folder.rglob("*"):
            if src.is_file():
                twin = received / src.relative_to(folder)
                assert twin.read_bytes() == src.read_bytes()
        assert top_level_entries(tmp_path / "dst", extracted) == [received]

    def test_windows_style_paths_from_an_older_sender_are_rebuilt(self, tmp_path):
        folder = make_tree(tmp_path / "src")
        metadata, data = pack_files([folder])
        for f in metadata.files:
            f.relative_path = f.relative_path.replace("/", "\\")
        unpack_files(metadata, data, tmp_path / "dst")
        assert (tmp_path / "dst" / "Project Files" / "sub dir" / "deeper" / "data.bin").exists()


class TestLazyTransferSourceMapping:
    def test_relative_paths_use_forward_slashes(self, tmp_path):
        metadata = create_file_metadata([make_tree(tmp_path)], "t1")
        assert all("\\" not in f.relative_path for f in metadata.files)

    def test_file_after_a_folder_maps_to_itself(self, tmp_path):
        """A plain file listed after a folder used to be mapped by its position
        in the selection, so the peer was served a file from inside the folder."""
        folder = make_tree(tmp_path)
        loose = tmp_path / "loose.bin"
        loose.write_bytes(b"loose file")

        metadata = create_file_metadata([folder, loose], "t2")
        registry = FileRegistry()
        try:
            registry.register_announced("t2", metadata, [folder, loose])
            for f in metadata.files:
                source = registry.get_file_for_transfer("t2", f.file_index)
                expected = tmp_path.joinpath(*f.relative_path.split("/"))
                assert source == expected, f.relative_path
        finally:
            registry.stop()

    def test_files_sharing_a_name_map_to_their_own_sources(self, tmp_path):
        paths = []
        for parent in ("a", "b"):
            path = tmp_path / parent / "README.md"
            path.parent.mkdir()
            path.write_text(parent)
            paths.append(path)

        registry = FileRegistry()
        try:
            registry.register_announced("t3", create_file_metadata(paths, "t3"), paths)
            assert [registry.get_file_for_transfer("t3", i) for i in range(2)] == paths
        finally:
            registry.stop()
