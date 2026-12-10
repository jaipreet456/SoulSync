import os

import pytest

from ssbridge.paths import MARKER_NAME, SafeRoot, UnsafePathError, sanitize_component, validate_destination_root


def test_sanitize_component_strips_dangerous_characters():
    assert sanitize_component("AC/DC") == "AC-DC"
    assert sanitize_component("..") == "Unknown"
    assert sanitize_component(".hidden") == "hidden"
    assert sanitize_component("Title: Part 1?") == "Title - Part 1"
    assert sanitize_component("  trailing dots... ") == "trailing dots"
    assert sanitize_component("") == "Unknown"
    assert sanitize_component("a\x00b\x1fc") == "abc"
    long_name = "é" * 300
    assert len(sanitize_component(long_name).encode()) <= 180


def test_saferoot_refuses_paths_outside_root(tmp_path):
    root = SafeRoot(str(tmp_path / "dest"))
    root.ensure_root()
    with pytest.raises(UnsafePathError):
        root.check(str(tmp_path / "library" / "x.flac"))
    with pytest.raises(UnsafePathError):
        root.check(os.path.join(root.root, "..", "escape"))
    # components are sanitised, so traversal is impossible through path()
    assert root.path("..", "..", "etc").startswith(root.root)


def test_saferoot_refuses_symlink_escape(tmp_path):
    library = tmp_path / "library"
    library.mkdir()
    root = SafeRoot(str(tmp_path / "dest"))
    root.ensure_root()
    os.symlink(library, os.path.join(root.root, "Artist"))
    with pytest.raises(UnsafePathError):
        root.ensure_dir(os.path.join(root.root, "Artist", "Album"))
    assert not (library / "Album").exists()


def test_move_never_overwrites(tmp_path):
    root = SafeRoot(str(tmp_path / "dest"))
    root.ensure_root()
    target_dir = os.path.join(root.root, "Artist", "Album")
    os.makedirs(target_dir)
    existing = os.path.join(target_dir, "Song.flac")
    with open(existing, "w") as handle:
        handle.write("original")

    src = os.path.join(root.root, ".incoming", "1", "Song.flac")
    os.makedirs(os.path.dirname(src))
    with open(src, "w") as handle:
        handle.write("new")

    final = root.move_file(src, target_dir, "Song.flac")
    assert final.endswith("Song (2).flac")
    assert open(existing).read() == "original"
    assert open(final).read() == "new"
    assert not os.path.exists(src)


def test_move_refuses_source_outside_root(tmp_path):
    outside = tmp_path / "library" / "a.flac"
    outside.parent.mkdir()
    outside.write_text("x")
    root = SafeRoot(str(tmp_path / "dest"))
    root.ensure_root()
    with pytest.raises(UnsafePathError):
        root.move_file(str(outside), root.root, "a.flac")
    assert outside.exists()


def test_remove_empty_dirs_never_removes_root_or_nonempty(tmp_path):
    root = SafeRoot(str(tmp_path / "dest"))
    root.ensure_root()
    deep = os.path.join(root.root, ".incoming", "5")
    os.makedirs(deep)
    root.remove_empty_dirs(deep)
    assert not os.path.exists(os.path.join(root.root, ".incoming"))
    assert os.path.isdir(root.root)


def test_validate_destination_root(tmp_path):
    library = tmp_path / "soulseek"
    (library / "Radiohead").mkdir(parents=True)
    (library / "Radiohead" / "song.flac").write_text("x")

    assert validate_destination_root(str(library / "SoulSync-Test"), [str(library)]) == []
    assert validate_destination_root(str(library), [str(library)])          # the library itself
    assert validate_destination_root(str(tmp_path), [str(library)])         # contains the library
    assert validate_destination_root(str(library / "Radiohead"), [str(library)])  # existing non-empty folder
    assert validate_destination_root("relative/path", [str(library)])

    dest = library / "SoulSync-Test"
    dest.mkdir()
    (dest / MARKER_NAME).write_text("")
    (dest / "Artist").mkdir()
    assert validate_destination_root(str(dest), [str(library)]) == []
