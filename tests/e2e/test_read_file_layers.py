"""``read_file_layers``: the file layers only, with the app and host layers under a root the caller names.

Every test writes real files under ``tmp_path`` and reads them through the public function; the
parity tests read the same files through ``read_config`` and require the same data and provenance.
"""

from __future__ import annotations

import re
import socket
from pathlib import Path

import pytest

from lib_layered_config import (
    Config,
    Layer,
    LayerLoadError,
    LayerRootNotAbsoluteError,
    SourceInfo,
    ValidationError,
    default_env_prefix,
    read_config,
    read_file_layers,
)
from lib_layered_config.adapters.path_resolvers.default import DefaultPathResolver
from tests.support import LayeredSandbox, create_layered_sandbox
from tests.support.os_markers import os_agnostic

VENDOR = "Acme"
APP = "FileLayers"
SLUG = "file-layers"

#: The variables that move the app and host layers' root for ``read_config``, on some platform.
ROOT_VARIABLES = (
    "LIB_LAYERED_CONFIG_ETC",
    "LIB_LAYERED_CONFIG_MAC_APP_ROOT",
    "LIB_LAYERED_CONFIG_PROGRAMDATA",
    "ProgramData",
    "SystemDrive",
)

NOT_SENSITIVE = ("limits.max_token_bytes",)


@pytest.fixture()
def sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> LayeredSandbox:
    """A sandbox for this platform with its roots applied, started from an empty working directory."""
    created = create_layered_sandbox(tmp_path, vendor=VENDOR, app=APP, slug=SLUG)
    created.apply_env(monkeypatch)
    workdir = tmp_path / "work"
    workdir.mkdir()
    monkeypatch.chdir(workdir)
    return created


def _system_root(sandbox: LayeredSandbox) -> Path:
    """The root the sandbox's app layer sits under, as this platform's layout names it."""
    for name in ("LIB_LAYERED_CONFIG_PROGRAMDATA", "LIB_LAYERED_CONFIG_MAC_APP_ROOT", "LIB_LAYERED_CONFIG_ETC"):
        if name in sandbox.env:
            return Path(sandbox.env[name])
    raise AssertionError("the sandbox names no system root")


def _host_file() -> str:
    return f"{socket.gethostname()}.toml"


def _profiled(relative: str, profile: str | None) -> str:
    return relative if profile is None else f"profile/{profile}/{relative}"


def _write_every_file_layer(sandbox: LayeredSandbox, profile: str | None = None) -> Path:
    """Write defaults, app (with a ``config.d`` JSON file), host and user files; return the defaults file."""
    defaults = sandbox.start_dir.parent / "defaults.toml"
    defaults.parent.mkdir(parents=True, exist_ok=True)
    defaults.write_text(
        '[service]\nname = "defaults"\ntimeout = 5\n[limits]\nmax_token_bytes = 64\n[db]\npassword = "d"\n',
        encoding="utf-8",
    )
    sandbox.write("app", _profiled("config.toml", profile), content='[service]\nname = "app"\nretries = 2\n')
    sandbox.write("app", _profiled("config.d/10-extra.json", profile), content='{"service": {"region": "eu"}}')
    # A profile's host file sits under profile/<name>/hosts/, not under the base hosts/ directory.
    sandbox.write("app", _profiled(f"hosts/{_host_file()}", profile), content="[service]\ntimeout = 9\n")
    sandbox.write("user", _profiled("config.toml", profile), content='[service]\nname = "user"\n')
    return defaults


def _origin(config: Config, key: str) -> SourceInfo:
    """The source of *key*, which every key these tests read has."""
    source = config.origin(key)
    assert source is not None, key
    return source


def _assert_same(left: Config, right: Config) -> None:
    assert left.as_dict() == right.as_dict()
    assert left.as_dict(redact=True) == right.as_dict(redact=True)
    keys = ("service.name", "service.timeout", "service.retries", "service.region", "limits.max_token_bytes")
    assert [_origin(left, key) for key in keys] == [_origin(right, key) for key in keys]


@os_agnostic
@pytest.mark.parametrize("profile", [None, "staging"])
def test_the_file_layers_read_as_read_config_reads_them(sandbox: LayeredSandbox, profile: str | None) -> None:
    """App, host and user (asked for) plus defaults: the data, the provenance and the declaration of read_config."""
    defaults = _write_every_file_layer(sandbox, profile)

    expected = read_config(
        vendor=VENDOR,
        app=APP,
        slug=SLUG,
        profile=profile,
        default_file=defaults,
        dotenv_path=sandbox.start_dir / "absent.env",
        not_sensitive=NOT_SENSITIVE,
    )
    got = read_file_layers(
        vendor=VENDOR,
        app=APP,
        slug=SLUG,
        system_root=_system_root(sandbox),
        layers=(Layer.APP, Layer.HOST, Layer.USER),
        default_file=defaults,
        profile=profile,
        not_sensitive=NOT_SENSITIVE,
    )

    assert got.get("service.name") == "user"
    assert _origin(got, "service.timeout")["layer"] == "host"
    assert got.as_dict(redact=True).get("limits") == {"max_token_bytes": 64}
    _assert_same(got, expected)


@os_agnostic
def test_the_user_layer_is_read_only_when_asked_for(sandbox: LayeredSandbox) -> None:
    """Without Layer.USER the user file is not read, and the app value stands."""
    _write_every_file_layer(sandbox)
    root = _system_root(sandbox)

    admin = read_file_layers(vendor=VENDOR, app=APP, slug=SLUG, system_root=root)
    with_user = read_file_layers(
        vendor=VENDOR, app=APP, slug=SLUG, system_root=root, layers=(Layer.APP, Layer.HOST, Layer.USER)
    )

    assert (admin.get("service.name"), _origin(admin, "service.name")["layer"]) == ("app", "app")
    assert (with_user.get("service.name"), _origin(with_user, "service.name")["layer"]) == ("user", "user")


@os_agnostic
@pytest.mark.parametrize("variable", ROOT_VARIABLES)
def test_no_environment_variable_moves_the_system_root(
    sandbox: LayeredSandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, variable: str
) -> None:
    """A root variable pointing at a decoy tree changes nothing: the root the caller passed is read."""
    root = _system_root(sandbox)
    sandbox.write("app", "config.toml", content='[update]\nshare = "real"\n')
    decoy = tmp_path / "decoy"
    for directory in (decoy / "xdg" / SLUG, decoy / SLUG, decoy / VENDOR / APP):
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "config.toml").write_text('[update]\nshare = "decoy"\n', encoding="utf-8")
    for name in ROOT_VARIABLES:
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.upper(), raising=False)
    monkeypatch.setenv(variable, str(decoy))

    config = read_file_layers(vendor=VENDOR, app=APP, slug=SLUG, system_root=root)

    assert config.get("update.share") == "real"
    path = _origin(config, "update.share")["path"]
    assert path is not None
    assert Path(path).is_relative_to(root)


@os_agnostic
def test_neither_dotenv_nor_prefix_variables_are_read(sandbox: LayeredSandbox, monkeypatch: pytest.MonkeyPatch) -> None:
    """A .env in the working directory and a <SLUG>___ variable set the same key; the app file still wins."""
    sandbox.write("app", "config.toml", content='[update]\nshare = "app"\nexe = "app.exe"\n')
    (Path.cwd() / ".env").write_text("UPDATE__SHARE=dotenv\nUPDATE__EXTRA=dotenv\n", encoding="utf-8")
    monkeypatch.setenv(f"{default_env_prefix(SLUG)}UPDATE__EXE", "env.exe")
    monkeypatch.setenv(f"{default_env_prefix(SLUG)}UPDATE__OTHER", "env")

    config = read_file_layers(vendor=VENDOR, app=APP, slug=SLUG, system_root=_system_root(sandbox))

    assert config.as_dict() == {"update": {"share": "app", "exe": "app.exe"}}
    assert {_origin(config, key)["layer"] for key in ("update.share", "update.exe")} == {"app"}


@os_agnostic
def test_a_relative_system_root_is_refused(sandbox: LayeredSandbox) -> None:
    sandbox.write("app", "config.toml", content="[a]\nb = 1\n")

    with pytest.raises(LayerRootNotAbsoluteError, match="not an absolute path"):
        read_file_layers(vendor=VENDOR, app=APP, slug=SLUG, system_root=Path("relative") / "root")


@os_agnostic
def test_a_file_that_does_not_parse_raises_layer_load_error(sandbox: LayeredSandbox) -> None:
    broken = sandbox.write("app", "config.toml", content="[a\nb = 1\n")

    with pytest.raises(LayerLoadError, match=broken.name):
        read_file_layers(vendor=VENDOR, app=APP, slug=SLUG, system_root=_system_root(sandbox))


@os_agnostic
@pytest.mark.parametrize("layer", [Layer.DEFAULTS, Layer.DOTENV, Layer.ENV])
def test_a_layer_that_is_not_a_file_layer_is_refused(sandbox: LayeredSandbox, layer: Layer) -> None:
    with pytest.raises(ValidationError, match=layer.value):
        read_file_layers(vendor=VENDOR, app=APP, slug=SLUG, system_root=_system_root(sandbox), layers=(layer,))


@os_agnostic
def test_a_single_layer_instead_of_a_collection_is_refused(sandbox: LayeredSandbox) -> None:
    with pytest.raises(TypeError, match="collection"):
        read_file_layers(
            vendor=VENDOR,
            app=APP,
            slug=SLUG,
            system_root=_system_root(sandbox),
            layers=Layer.APP,  # pyright: ignore[reportArgumentType] - the refusal under test
        )


@os_agnostic
def test_the_reference_example_runs_and_prints_what_it_says(
    sandbox: LayeredSandbox, capsys: pytest.CaptureFixture[str]
) -> None:
    """The docs/python-api.md example, run as written, prints the output the reference states."""
    reference = Path(__file__).resolve().parents[2] / "docs" / "python-api.md"
    text = reference.read_text(encoding="utf-8")
    start = text.index("### `read_file_layers`")
    section = text[start : text.index("\n---\n", start)]
    blocks = re.findall(r"^```python\n(.*?)^```", section, flags=re.MULTILINE | re.DOTALL)
    stated = re.search(r"\*\*Output:\*\* `([^`]+)`", section)
    assert len(blocks) == 1
    assert stated is not None

    exec(blocks[0], {})  # noqa: S102 - the reference's own example

    assert capsys.readouterr().out.strip() == stated.group(1)


@os_agnostic
@pytest.mark.parametrize("platform", ["linux", "darwin", "win32"])
def test_a_pinned_resolver_writes_under_the_pinned_root(tmp_path: Path, platform: str) -> None:
    """``DefaultPathResolver(system_root=...)`` pins the deploy destination too, over every root variable."""
    decoy = str(tmp_path / "decoy")
    resolver = DefaultPathResolver(
        vendor=VENDOR,
        app=APP,
        slug=SLUG,
        platform=platform,
        hostname="box",
        env=dict.fromkeys(ROOT_VARIABLES, decoy),
        system_root=tmp_path / "root",
    )

    for layer in (Layer.APP, Layer.HOST):
        assert resolver.destination_for(layer).is_relative_to(tmp_path / "root")
