import plistlib

import pytest

from deploy import manage


@pytest.fixture
def previous_install(tmp_path, monkeypatch):
    root = tmp_path / "PrintStudio"
    data, app, logs = root / "data", root / "app", tmp_path / "logs"
    previous, candidate = root / "releases" / "previous", root / "releases" / "candidate"
    plist = tmp_path / "launch.plist"
    for directory in (data, previous, candidate):
        directory.mkdir(parents=True)
    app.symlink_to(previous)
    settings = plistlib.dumps({"ProgramArguments": ["python", "-m", "hub", "serve", "--admin-port", "8780"]})
    plist.write_bytes(settings)
    (data / "fixture").write_bytes(b"old data")
    (data / "hub.sqlite3").write_bytes(b"old database")
    for name, value in {
        "ROOT": root, "DATA": data, "ACTIVE": app, "RELEASES": root / "releases", "LOGS": logs, "PLIST": plist,
    }.items():
        monkeypatch.setattr(manage, name, value)
    monkeypatch.setattr(manage, "_stage_release", lambda **_: candidate)
    monkeypatch.setattr(manage, "loaded", lambda: True)
    return data, app, previous, candidate, settings


@pytest.mark.parametrize("can_stop_candidate", [True, False])
def test_failed_install_preserves_original_database_and_never_ungates_candidate(
    previous_install, monkeypatch, can_stop_candidate,
):
    data, app, previous, candidate, settings = previous_install
    stops, starts = [], []

    def stop():
        stops.append(True)
        if len(stops) > 1 and not can_stop_candidate:
            raise manage.ControlError("candidate cannot stop")

    def start():
        starts.append(app.resolve())
        if starts[-1] == candidate:
            assert (data / "upgrade.pending").exists()
            (data / "fixture").write_bytes(b"candidate data")
            (data / "hub.sqlite3").write_bytes(b"migrated database")

    def wait_ready(_port):
        if app.resolve() == candidate:
            raise manage.ControlError("candidate readiness failed")

    monkeypatch.setattr(manage, "stop", stop)
    monkeypatch.setattr(manage, "start", start)
    monkeypatch.setattr(manage, "_wait_ready", wait_ready)
    args = manage.parser().parse_args(["install"])
    with pytest.raises(manage.ControlError):
        manage.install(args)
    recovery, = (manage.ROOT / "recovery").iterdir()
    if can_stop_candidate:
        assert starts == [candidate, previous]
        assert app.resolve() == previous and manage.PLIST.read_bytes() == settings
        assert (data / "hub.sqlite3").read_bytes() == b"old database"
        assert not (data / "upgrade.pending").exists()
        assert (recovery / "failed-data" / "upgrade.pending").exists()
        assert (recovery / "failed-data" / "fixture").read_bytes() == b"candidate data"
    else:
        assert starts == [candidate]
        assert app.resolve() == candidate and (data / "upgrade.pending").exists()
        assert (recovery / "previous-data" / "hub.sqlite3").read_bytes() == b"old database"
