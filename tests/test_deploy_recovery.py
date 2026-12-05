import plistlib

import pytest

from deploy import manage


@pytest.mark.parametrize("custom_profile", [True, False])
def test_setup_a4_uses_the_installed_hubs_profile_without_stopping_it(tmp_path, monkeypatch, custom_profile):
    from hub.printing import calibrate

    queue_name = "Brother_DCP_T735DW"
    data = tmp_path / "existing Hub data"
    profile = tmp_path / "print profiles" / "custom.json"
    arguments = ["python", "-m", "hub", "serve", "--data-dir", str(data)]
    if custom_profile:
        arguments.extend(("--profile", str(profile)))
    monkeypatch.setattr(manage, "read_plist", lambda: {"ProgramArguments": arguments})
    monkeypatch.setattr(manage, "ROOT", tmp_path / "management")
    monkeypatch.setattr(manage, "require_mac", lambda: None)
    monkeypatch.setattr(manage, "stop", lambda: pytest.fail("setup-a4 stopped the running Hub"))
    monkeypatch.setattr(manage, "start", lambda: pytest.fail("setup-a4 started the Hub"))
    requests = []
    monkeypatch.setattr(calibrate, "configure_a4", lambda adapter, *args: requests.append(args))

    assert manage.main(["setup-a4", "--queue", queue_name]) == 0
    assert requests == [(queue_name, profile if custom_profile else data / "capability-profile.json", "all")]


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
