"""First start: folders come from Nicotine+'s own configuration, never hard-coded paths."""

from types import SimpleNamespace

from fakes import FakeCore, FakeEvents
from ssbridge.service import Service


def nicotine_config(download, *shares):
    return SimpleNamespace(sections={"transfers": {
        "downloaddir": str(download), "shared": [(f"s{i}", str(path)) for i, path in enumerate(shares)],
        "buddyshared": []}})


def test_first_start_uses_nicotine_folders_and_persists_them(tmp_path):
    music, other = tmp_path / "music", tmp_path / "other"
    (music / "Artist").mkdir(parents=True)
    other.mkdir()
    before = sorted(p.name for p in music.iterdir())
    core = FakeCore(str(tmp_path / "incomplete"))
    core.config = nicotine_config(music, music, other)
    service = Service(core, FakeEvents(), data_dir=str(tmp_path / "data"), start_api=False)
    service.start()
    settings = service.settings.as_dict()
    service.stop()
    assert settings["library_roots"] == [str(music), str(other)]
    assert settings["dest_root"] == str(music / "SoulSync-Test")
    assert (music / "SoulSync-Test" / ".soulsync-root").is_file()
    assert sorted(p.name for p in music.iterdir()) == sorted(before + ["SoulSync-Test"])

    # Later starts keep the saved folders even if Nicotine+'s configuration changes
    core.config = nicotine_config(other)
    again = Service(core, FakeEvents(), data_dir=str(tmp_path / "data"), start_api=False)
    again.start()
    assert again.settings.get("dest_root") == str(music / "SoulSync-Test")
    again.stop()


def test_without_nicotine_config_nothing_is_created(tmp_path):
    core = FakeCore(str(tmp_path / "incomplete"))
    service = Service(core, FakeEvents(), data_dir=str(tmp_path / "data"), start_api=False)
    service.start()
    assert service.settings.get("dest_root") == ""
    assert service.startup_problems
    service.stop()
    assert sorted(p.name for p in tmp_path.iterdir()) == ["data"]
