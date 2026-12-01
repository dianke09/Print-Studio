from hashlib import sha256
from pathlib import Path
import plistlib
from subprocess import CompletedProcess

import pytest

from deploy import manage


def _arguments(*options):
    return manage.parser().parse_args(["install", *options])


def test_install_environment_enables_preserves_and_disables_model(tmp_path):
    model = tmp_path / "reference model.onnx"
    model.write_bytes(b"installer checksum fixture")
    digest = sha256(model.read_bytes()).hexdigest()
    prior = {"EnvironmentVariables": {"PRINT_STUDIO_SOFFICE": "/opt/office/program/soffice"}}

    enabled = manage._launch_environment(
        _arguments("--matting-model", str(model), "--matting-sha256", digest.upper()), prior,
    )
    assert enabled == {
        **manage.DEFAULT_LAUNCH_ENVIRONMENT,
        "PRINT_STUDIO_SOFFICE": "/opt/office/program/soffice",
        manage.MATTING_MODEL_ENV: str(model.resolve()),
        manage.MATTING_SHA256_ENV: digest,
    }
    updated_plist = plistlib.loads(manage._launch_plist(tmp_path / "staged", ["--lan-host", "127.0.0.1"], enabled))
    assert updated_plist["EnvironmentVariables"] == enabled
    assert manage._launch_environment(_arguments(), updated_plist) == enabled

    disabled = manage._launch_environment(_arguments("--disable-matting"), updated_plist)
    assert disabled == manage.DEFAULT_LAUNCH_ENVIRONMENT | prior["EnvironmentVariables"]
    assert model.is_file()


def test_bad_model_configuration_keeps_values_out_of_errors(tmp_path):
    model = tmp_path / "local model.onnx"
    model.write_bytes(b"installer checksum fixture")
    digest = sha256(model.read_bytes()).hexdigest()
    with pytest.raises(manage.ControlError, match="同时指定"):
        manage._launch_environment(_arguments("--matting-model", str(model)), {})
    with pytest.raises(manage.ControlError, match="绝对路径"):
        manage._launch_environment(
            _arguments("--matting-model", model.name, "--matting-sha256", digest), {},
        )
    with pytest.raises(manage.ControlError, match="SHA-256 校验失败") as failure:
        manage._launch_environment(
            _arguments("--matting-model", str(model), "--matting-sha256", "0" * 64), {},
        )
    assert str(model) not in str(failure.value)
    assert digest not in str(failure.value)
    with pytest.raises(manage.ControlError, match="不能"):
        manage._launch_environment(
            _arguments("--disable-matting", "--matting-model", str(model), "--matting-sha256", digest), {},
        )


@pytest.mark.parametrize("matting", [False, True])
def test_staged_uv_sync_adds_matting_extra_only_when_configured(tmp_path, monkeypatch, matting):
    source = tmp_path / "source"
    source.mkdir()
    for file in ("pyproject.toml", "uv.lock"):
        (source / file).touch()
    monkeypatch.setattr(manage, "SOURCE", source)
    monkeypatch.setattr(manage, "RELEASES", tmp_path / "releases")
    monkeypatch.setattr(manage.shutil, "which", lambda _: "/test/uv")
    calls = []

    def run(args, **kwargs):
        calls.append((args, kwargs))
        return CompletedProcess(args, 0)

    monkeypatch.setattr(manage.subprocess, "run", run)
    release = manage._stage_release(matting=matting)

    command, options = calls[0]
    assert command[:4] == ["/test/uv", "sync", "--locked", "--no-dev"]
    assert Path(options["env"]["UV_PROJECT_ENVIRONMENT"]) == release / ".venv"
    if matting:
        assert command[-2:] == ["--extra", "matting"]
        probe, probe_options = calls[1]
        assert probe[:3] == [str(release / ".venv/bin/python"), "-I", "-c"]
        assert "CPUExecutionProvider" in probe[3]
        assert probe_options["cwd"] == release
    else:
        assert "--extra" not in command
        assert len(calls) == 1
