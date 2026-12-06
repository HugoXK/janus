from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Optional
from urllib.parse import unquote, urlsplit, urlunsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

try:  # Python 3.11+
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python < 3.11
    try:
        import tomli as tomllib  # type: ignore[no-redef]
    except ModuleNotFoundError:  # pragma: no cover - optional fallback
        tomllib = None  # type: ignore[assignment]

PROVIDER_ENV = {
    "tiingo_api_key": "TIINGO_API_KEY",
    "fred_api_key": "FRED_API_KEY",
    "newsapi_api_key": "NEWSAPI_API_KEY",
    "marketaux_api_key": "MARKETAUX_API_KEY",
    "sec_user_agent": "SEC_USER_AGENT",
}

LOG_LEVELS = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}


class ConfigError(ValueError):
    """A settings value was rejected, with a stable machine-readable code."""

    def __init__(self, message: str, *, code: str) -> None:
        super().__init__(message)
        self.code = code

DSN_SCHEMES = frozenset({"postgresql"})
#: Query parameters a DSN may carry that are secrets, matched case-insensitively.
DSN_SECRET_PARAMS = frozenset(
    {"password", "passwd", "pwd", "sslpassword", "token", "secret"}
)


def _validated_dsn(value: str) -> str:
    """Reject a DSN the store cannot open, without echoing its password."""

    try:
        parts = urlsplit(value)
    except ValueError:
        # ``urlsplit`` rejects a malformed URL (an unclosed IPv6 literal, say)
        # with a bare ValueError; the value itself may hold a credential, so
        # the message names no part of it.
        raise ConfigError(
            "invalid DSN; expected scheme://host/database",
            code="dsn_invalid",
        ) from None
    if parts.scheme not in DSN_SCHEMES:
        raise ConfigError(
            f"unsupported DSN scheme {parts.scheme!r}; "
            f"expected one of {sorted(DSN_SCHEMES)}",
            code="dsn_invalid",
        )
    try:
        _port = parts.port
    except ValueError:
        # urlsplit defers port parsing; reading it raises. Only the host is
        # safe to echo: the userinfo may hold a password.
        raise ConfigError(
            f"invalid port in DSN for host {parts.hostname or '<unknown>'}",
            code="dsn_invalid",
        ) from None
    if not parts.hostname:
        raise ConfigError(
            f"DSN for scheme {parts.scheme!r} must name a host",
            code="dsn_invalid",
        )
    if not parts.path or parts.path == "/":
        raise ConfigError(
            f"DSN for host {parts.hostname} must name a database",
            code="dsn_invalid",
        )
    return value


def _redacted_pairs(text: str) -> str:
    """``text`` with the value of every secret-bearing ``key=value`` masked."""

    if not text:
        return text
    pairs = []
    for pair in text.split("&"):
        key, sep, _value = pair.partition("=")
        # ``unquote`` first: libpq decodes the keyword, so ``pass%77ord``
        # is the same secret-bearing parameter as ``password``.
        if sep and unquote(key).lower() in DSN_SECRET_PARAMS:
            pairs.append(f"{key}=***")
        else:
            pairs.append(pair)
    return "&".join(pairs)


def _redacted_dsn(dsn: str) -> str:
    """The DSN with every credential replaced by ``***``; never the raw value.

    Both a userinfo password (``user:***@host``) and a secret-bearing query or
    fragment parameter (``?password=***``) are masked, and the result is always
    rebuilt from parts so no branch can fall back to the raw string.
    """

    parts = urlsplit(dsn)
    netloc = parts.netloc
    if "@" in netloc:
        userinfo, _, hostinfo = netloc.rpartition("@")
        if parts.password is not None:
            user = userinfo.partition(":")[0]
            userinfo = f"{user}:***"
        netloc = f"{userinfo}@{hostinfo}"
    return urlunsplit(
        (
            parts.scheme,
            netloc,
            parts.path,
            _redacted_pairs(parts.query),
            _redacted_pairs(parts.fragment),
        )
    )


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    detail: str
    critical: bool = True


@dataclass(frozen=True)
class Settings:
    """Local-first settings.

    Precedence is: CLI overrides > environment variables > config file >
    defaults. Provider keys are kept out of ``repr`` and are masked by
    ``redacted()``.
    """

    home: Path = Path.home() / ".janus"
    db_path: Optional[Path] = None
    timezone: str = "UTC"
    log_level: str = "INFO"
    providers: dict[str, str] = field(default_factory=dict, repr=False)
    data: dict[str, Any] = field(default_factory=dict)
    config_path: Optional[Path] = None
    dsn: Optional[str] = field(default=None, repr=False)

    @property
    def database(self) -> str:
        return str(self.db_path) if self.db_path is not None else str(self.home / "janus.db")

    def ensure_home(self) -> Path:
        self.home.mkdir(parents=True, exist_ok=True)
        return self.home

    def redacted(self) -> dict[str, Any]:
        return {
            "home": str(self.home),
            "database": self.database,
            "dsn": _redacted_dsn(self.dsn) if self.dsn else None,
            "timezone": self.timezone,
            "log_level": self.log_level,
            "config_path": str(self.config_path) if self.config_path else None,
            "providers": {
                key: ("***" if value else "") for key, value in self.providers.items()
            },
            "data": self.data,
        }

    def doctor(self) -> list[Check]:
        checks: list[Check] = []
        checks.append(
            Check(
                "home",
                _writable(self.home),
                f"{self.home} (writable: {_writable(self.home)})",
            )
        )
        db_parent = self.db_path.parent if self.db_path else self.home
        checks.append(
            Check(
                "database",
                _writable(db_parent),
                f"{self.database} (parent writable: {_writable(db_parent)})",
            )
        )

        try:
            ZoneInfo(self.timezone)
            timezone_ok = True
            timezone_detail = self.timezone
        except ZoneInfoNotFoundError:
            timezone_ok = False
            timezone_detail = f"unknown timezone: {self.timezone}"
        checks.append(Check("timezone", timezone_ok, timezone_detail))

        checks.append(
            Check(
                "clock",
                True,
                datetime.now(timezone.utc).isoformat(),
            )
        )

        if self.config_path is None:
            checks.append(Check("config", True, "no config file requested", critical=False))
        elif self.config_path.exists():
            checks.append(Check("config", True, str(self.config_path), critical=False))
        else:
            checks.append(
                Check(
                    "config",
                    False,
                    f"not found: {self.config_path}",
                    critical=False,
                )
            )

        for provider, env_name in PROVIDER_ENV.items():
            present = bool(self.providers.get(provider))
            checks.append(
                Check(
                    f"provider:{provider}",
                    present,
                    "configured" if present else f"set {env_name}",
                    critical=False,
                )
            )
        return checks


def _writable(path: Path) -> bool:
    current = path
    while not current.exists() and current != current.parent:
        current = current.parent
    return os.access(current, os.W_OK)


def _load_toml(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    if tomllib is None:  # pragma: no cover - only on minimal Python builds
        raise RuntimeError(
            "TOML config requires Python 3.11+ or the 'tomli' package"
        )
    with path.open("rb") as handle:
        return tomllib.load(handle)


def load_settings(
    config_path: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
    overrides: Optional[Mapping[str, Any]] = None,
) -> Settings:
    """Load settings with deterministic precedence."""

    environment = os.environ if env is None else env
    overrides = dict(overrides or {})

    default_home = Path(environment.get("JANUS_HOME", Path.home() / ".janus")).expanduser()
    config_value = config_path
    if config_value is None:
        config_value = Path(
            environment.get("JANUS_CONFIG", str(default_home / "config.toml"))
        )
    candidate_config = config_value.expanduser()
    raw = _load_toml(candidate_config)

    def pick(key: str, env_key: str, default: Any) -> Any:
        if key in overrides:
            return overrides[key]
        if env_key in environment:
            return environment[env_key]
        if key in raw:
            return raw[key]
        return default

    home = Path(pick("home", "JANUS_HOME", default_home)).expanduser()
    db_raw = pick("db_path", "JANUS_DB", raw.get("db_path"))
    db_path = Path(db_raw).expanduser() if db_raw else None
    timezone_name = str(pick("timezone", "JANUS_TIMEZONE", "UTC"))
    log_level = str(pick("log_level", "JANUS_LOG_LEVEL", "INFO")).upper()
    dsn_raw = pick("dsn", "JANUS_DSN", None)
    dsn = _validated_dsn(str(dsn_raw)) if dsn_raw else None

    providers = {
        key: str(value)
        for key, value in dict(raw.get("providers", {})).items()
        if value is not None
    }
    for key, env_name in PROVIDER_ENV.items():
        if env_name in environment:
            providers[key] = environment[env_name]
    if "providers" in overrides:
        providers.update(
            {key: str(value) for key, value in dict(overrides["providers"]).items()}
        )

    data = dict(raw.get("data", {}))
    if "data" in overrides:
        data.update(dict(overrides["data"]))

    try:
        ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError as exc:
        raise ValueError(f"unknown timezone: {timezone_name}") from exc
    if log_level not in LOG_LEVELS:
        raise ValueError(
            f"invalid log level: {log_level}; expected one of {sorted(LOG_LEVELS)}"
        )

    return Settings(
        home=home,
        db_path=db_path,
        timezone=timezone_name,
        log_level=log_level,
        providers=providers,
        data=data,
        config_path=candidate_config,
        dsn=dsn,
    )


DEFAULT_SETTINGS = Settings()
