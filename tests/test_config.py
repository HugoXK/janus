from __future__ import annotations

import json
from pathlib import Path

import pytest

from janus.config import ConfigError, load_settings


def test_defaults(tmp_path: Path) -> None:
    settings = load_settings(config_path=tmp_path / "missing.toml", env={})
    assert settings.timezone == "UTC"
    assert settings.log_level == "INFO"
    assert settings.database.endswith("janus.db")


def test_environment_wins_over_defaults(tmp_path: Path) -> None:
    settings = load_settings(
        config_path=tmp_path / "missing.toml",
        env={
            "JANUS_HOME": str(tmp_path / "home"),
            "JANUS_DB": str(tmp_path / "janus.db"),
            "JANUS_TIMEZONE": "Asia/Shanghai",
            "JANUS_LOG_LEVEL": "debug",
            "TIINGO_API_KEY": "secret-tiingo",
        },
    )
    assert settings.home == tmp_path / "home"
    assert settings.database == str(tmp_path / "janus.db")
    assert settings.timezone == "Asia/Shanghai"
    assert settings.log_level == "DEBUG"
    assert settings.providers["tiingo_api_key"] == "secret-tiingo"


def test_toml_config_is_loaded(tmp_path: Path) -> None:
    config = tmp_path / "config.toml"
    config.write_text(
        'timezone = "Asia/Shanghai"\n'
        'log_level = "warning"\n'
        "[providers]\n"
        'tiingo_api_key = "from-toml"\n'
        "[data]\n"
        'watchlist = ["ACME", "BETA"]\n'
    )
    settings = load_settings(config_path=config, env={})
    assert settings.timezone == "Asia/Shanghai"
    assert settings.log_level == "WARNING"
    assert settings.providers["tiingo_api_key"] == "from-toml"
    assert settings.data["watchlist"] == ["ACME", "BETA"]


def test_cli_overrides_win(tmp_path: Path) -> None:
    settings = load_settings(
        config_path=tmp_path / "missing.toml",
        env={"JANUS_TIMEZONE": "Asia/Shanghai"},
        overrides={"timezone": "Europe/London", "log_level": "ERROR"},
    )
    assert settings.timezone == "Europe/London"
    assert settings.log_level == "ERROR"


def test_invalid_timezone_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="unknown timezone"):
        load_settings(
            config_path=tmp_path / "missing.toml",
            env={"JANUS_TIMEZONE": "Mars/Olympus"},
        )


def test_redacted_masks_provider_secrets(tmp_path: Path) -> None:
    settings = load_settings(
        config_path=tmp_path / "missing.toml",
        env={"TIINGO_API_KEY": "super-secret"},
    )
    redacted = settings.redacted()
    assert redacted["providers"]["tiingo_api_key"] == "***"
    assert "super-secret" not in json.dumps(redacted)


def test_doctor_is_honest_about_optional_config(tmp_path: Path) -> None:
    settings = load_settings(
        config_path=tmp_path / "missing.toml",
        env={"JANUS_HOME": str(tmp_path / "home")},
    )
    checks = {check.name: check for check in settings.doctor()}
    assert checks["home"].ok
    assert checks["database"].ok
    assert checks["timezone"].ok
    assert not checks["config"].ok
    assert not checks["config"].critical
    assert not checks["provider:tiingo_api_key"].ok
    assert not checks["provider:tiingo_api_key"].critical


def test_ensure_home_creates_the_directory(tmp_path: Path) -> None:
    settings = load_settings(
        config_path=tmp_path / "missing.toml",
        env={"JANUS_HOME": str(tmp_path / "nested" / "home")},
    )
    created = settings.ensure_home()
    assert created.is_dir()


def test_dsn_redacted(tmp_path: Path) -> None:
    dsn = "postgresql://u:secret@db.example:5432/janus"
    settings = load_settings(
        config_path=tmp_path / "missing.toml",
        env={"JANUS_DSN": dsn},
    )
    assert settings.dsn == dsn
    redacted = settings.redacted()
    assert redacted["dsn"] == "postgresql://u:***@db.example:5432/janus"
    assert "secret" not in json.dumps(redacted)
    assert "secret" not in repr(settings)


def test_dsn_invalid_scheme(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as raised:
        load_settings(
            config_path=tmp_path / "missing.toml",
            env={"JANUS_DSN": "mysql://u:hunter2@db.example:3306/janus"},
        )
    assert raised.value.code == "dsn_invalid"
    assert "mysql" in str(raised.value)
    assert "hunter2" not in str(raised.value)


def test_dsn_invalid_port_names_only_the_host(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as raised:
        load_settings(
            config_path=tmp_path / "missing.toml",
            env={"JANUS_DSN": "postgresql://u:hunter2@db.example:notaport/janus"},
        )
    assert raised.value.code == "dsn_invalid"
    assert "db.example" in str(raised.value)
    assert "hunter2" not in str(raised.value)
    assert "notaport" not in str(raised.value)


def test_dsn_precedence(tmp_path: Path) -> None:
    config = tmp_path / "config.toml"
    config.write_text('dsn = "postgresql://file:filepw@file.example:5432/janus"\n')
    from_file = load_settings(config_path=config, env={})
    assert from_file.dsn == "postgresql://file:filepw@file.example:5432/janus"
    from_env = load_settings(
        config_path=config,
        env={"JANUS_DSN": "postgresql://env:envpw@env.example:5432/janus"},
    )
    assert from_env.dsn == "postgresql://env:envpw@env.example:5432/janus"
    assert "envpw" not in json.dumps(from_env.redacted())
    assert "filepw" not in json.dumps(from_env.redacted())


def test_dsn_unset(tmp_path: Path) -> None:
    settings = load_settings(config_path=tmp_path / "missing.toml", env={})
    assert settings.dsn is None
    assert settings.redacted()["dsn"] is None
    assert settings.database.endswith("janus.db")


def test_dsn_redacts_secret_query_parameters(tmp_path: Path) -> None:
    dsn = (
        "postgresql://u@db.example:5432/janus"
        "?PASSWORD=hunter2&TOKEN=tok-secret&sslMODE=require"
    )
    settings = load_settings(config_path=tmp_path / "missing.toml", env={"JANUS_DSN": dsn})
    redacted = settings.redacted()
    assert redacted["dsn"] == (
        "postgresql://u@db.example:5432/janus"
        "?PASSWORD=***&TOKEN=***&sslMODE=require"
    )
    for surface in (json.dumps(redacted), repr(settings)):
        assert "hunter2" not in surface
        assert "tok-secret" not in surface


def test_dsn_malformed_url_is_a_typed_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as raised:
        load_settings(
            config_path=tmp_path / "missing.toml",
            env={"JANUS_DSN": "postgresql://[::1/hunter2"},
        )
    assert raised.value.code == "dsn_invalid"
    assert "hunter2" not in str(raised.value)


def test_dsn_redacts_sslpassword_query_parameter(tmp_path: Path) -> None:
    dsn = "postgresql://u:userinfo-secret@db.example:5432/janus?sslpassword=ssl-secret"
    settings = load_settings(config_path=tmp_path / "missing.toml", env={"JANUS_DSN": dsn})
    redacted = settings.redacted()["dsn"]
    assert redacted == (
        "postgresql://u:***@db.example:5432/janus?sslpassword=***"
    )
    for surface in (redacted, json.dumps(settings.redacted()), repr(settings)):
        assert "ssl-secret" not in surface
        assert "userinfo-secret" not in surface


def test_dsn_redacts_a_percent_encoded_secret_key(tmp_path: Path) -> None:
    dsn = "postgresql://u:pw@db.example:5432/janus?pass%77ord=enc-secret"
    settings = load_settings(config_path=tmp_path / "missing.toml", env={"JANUS_DSN": dsn})
    redacted = settings.redacted()["dsn"]
    assert redacted.endswith("?pass%77ord=***")
    assert "enc-secret" not in redacted
    assert "enc-secret" not in json.dumps(settings.redacted())


def test_dsn_redacts_a_secret_fragment(tmp_path: Path) -> None:
    dsn = "postgresql://u:pw@db.example:5432/janus#password=frag-secret&sslmode=require"
    settings = load_settings(config_path=tmp_path / "missing.toml", env={"JANUS_DSN": dsn})
    redacted = settings.redacted()["dsn"]
    assert redacted.endswith("#password=***&sslmode=require")
    assert "frag-secret" not in redacted
    assert "frag-secret" not in repr(settings)
