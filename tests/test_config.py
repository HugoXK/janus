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


def test_configured_dsn_is_read_and_reaches_settings_database(tmp_path: Path) -> None:
    """#871: a supported DSN is now the database every store opener sees."""

    dsn = "postgresql://u:secret@db.example:5432/janus"
    settings = load_settings(config_path=tmp_path / "missing.toml", env={"JANUS_DSN": dsn})
    assert settings.dsn == dsn
    assert settings.database == dsn
    # The normal output paths must not echo the credential.
    assert "secret" not in repr(settings)
    redacted = settings.redacted()["database"]
    assert "secret" not in redacted
    assert redacted.startswith("postgresql://")
    assert "db.example" in redacted
    database_check = next(c for c in settings.doctor() if c.name == "database")
    assert "secret" not in database_check.detail


def test_unknown_dsn_scheme_is_refused_without_echoing_the_password(
    tmp_path: Path,
) -> None:
    with pytest.raises(ConfigError) as raised:
        load_settings(
            config_path=tmp_path / "missing.toml",
            env={"JANUS_DSN": "mysql://u:hunter2@db.example:3306/janus"},
        )
    assert raised.value.code == "dsn_unsupported"
    message = str(raised.value)
    assert "mysql" in message
    # The message names what this build does support, so the fix is obvious.
    assert "postgresql" in message
    assert "hunter2" not in message


def test_dsn_from_the_file_and_from_the_env_are_both_read(tmp_path: Path) -> None:
    """AC2: the config key is read too, and env wins as for every other key."""

    config = tmp_path / "config.toml"
    file_dsn = "postgresql://file:filepw@file.example:5432/janus"
    env_dsn = "postgresql://env:envpw@env.example:5432/janus"
    config.write_text(f'dsn = "{file_dsn}"\n')
    from_file = load_settings(config_path=config, env={})
    assert from_file.database == file_dsn

    from_env = load_settings(config_path=config, env={"JANUS_DSN": env_dsn})
    assert from_env.database == env_dsn
    assert "filepw" not in repr(from_env)


def test_unknown_dsn_in_the_file_is_refused_the_same_way(tmp_path: Path) -> None:
    config = tmp_path / "config.toml"
    config.write_text('dsn = "mysql://file:filepw@file.example:3306/janus"\n')
    with pytest.raises(ConfigError) as raised:
        load_settings(config_path=config, env={})
    assert raised.value.code == "dsn_unsupported"
    assert "filepw" not in str(raised.value)


def test_without_a_dsn_the_store_is_sqlite_and_redacted_has_no_dsn(
    tmp_path: Path,
) -> None:
    settings = load_settings(config_path=tmp_path / "missing.toml", env={})
    assert settings.dsn is None
    assert settings.database.endswith("janus.db")
    assert "dsn" not in settings.redacted()
    assert settings.redacted()["database"] == settings.database


def test_refused_dsn_never_echoes_query_secrets(tmp_path: Path) -> None:
    dsn = (
        "mysql://u@db.example:3306/janus"
        "?PASSWORD=hunter2&TOKEN=tok-secret&sslMODE=require"
    )
    with pytest.raises(ConfigError) as raised:
        load_settings(config_path=tmp_path / "missing.toml", env={"JANUS_DSN": dsn})
    assert raised.value.code == "dsn_unsupported"
    for secret in ("hunter2", "tok-secret"):
        assert secret not in str(raised.value)


def test_refused_dsn_never_echoes_userinfo(tmp_path: Path) -> None:
    dsn = "mysql://u:userinfo-secret@db.example:3306/janus?sslpassword=ssl-secret"
    with pytest.raises(ConfigError) as raised:
        load_settings(config_path=tmp_path / "missing.toml", env={"JANUS_DSN": dsn})
    assert raised.value.code == "dsn_unsupported"
    for secret in ("ssl-secret", "userinfo-secret"):
        assert secret not in str(raised.value)


def test_refused_dsn_never_echoes_malformed_values(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as raised:
        load_settings(
            config_path=tmp_path / "missing.toml",
            env={"JANUS_DSN": "mysql://[::1/hunter2"},
        )
    assert raised.value.code == "dsn_unsupported"
    assert "hunter2" not in str(raised.value)


def test_refused_dsn_never_echoes_percent_encoded_secrets(tmp_path: Path) -> None:
    dsn = "mysql://u:pw@db.example:3306/janus?pass%77ord=enc-secret"
    with pytest.raises(ConfigError) as raised:
        load_settings(config_path=tmp_path / "missing.toml", env={"JANUS_DSN": dsn})
    assert raised.value.code == "dsn_unsupported"
    assert "enc-secret" not in str(raised.value)


def test_refused_dsn_never_echoes_fragment_secrets(tmp_path: Path) -> None:
    dsn = "mysql://u:pw@db.example:3306/janus#password=frag-secret&sslmode=require"
    with pytest.raises(ConfigError) as raised:
        load_settings(config_path=tmp_path / "missing.toml", env={"JANUS_DSN": dsn})
    assert raised.value.code == "dsn_unsupported"
    assert "frag-secret" not in str(raised.value)
