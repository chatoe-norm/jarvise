"""Compose pins for A05: web key files, jobs/worker secrets dir, n8n without the repo."""

from __future__ import annotations

from tests.test_account_snapshot_compose import (
    _VALUE,
    COMPOSE,
    _bind,
    _compose,
    _default_of,
    _fill,
    _read_key_mount,
)
from tests.test_compose_env import _service_env

_DIR_MOUNT = "./secrets:/opt/jarvise/secrets:ro"
_SECRETS_DIR = "./secrets"
_SECRETS_TARGET = "/opt/jarvise/secrets"
_BARE_SOURCES = {".", "./", "..", "../"}
# resolve_binance_auth has no path default. This is the documented read PEM.
_READ_KEY_CONTAINER = "/opt/jarvise/secrets/binance-ed25519-prv.pem"
_WEB_FILE_MOUNTS = (
    (
        "WEB_READ_KEY_FILE",
        "./secrets/binance-ed25519-prv.pem",
        "BINANCE_API_PRIVATE_KEY_PATH",
        _READ_KEY_CONTAINER,
    ),
    (
        "WEB_PARTNER_WEB_KEY_FILE",
        "./secrets/partner_web.key",
        "JARVISE_PARTNER_WEB_KEY_PATH",
        "/opt/jarvise/secrets/partner_web.key",
    ),
    (
        "WEB_PARTNER_KYC_KEY_FILE",
        "./secrets/partner_kyc.key",
        "JARVISE_PARTNER_KYC_KEY_PATH",
        "/opt/jarvise/secrets/partner_kyc.key",
    ),
)


def _services() -> dict[str, dict[str, object]]:
    loaded = _compose()
    services = loaded["services"]
    assert isinstance(services, dict)
    return services


def _volumes(name: str) -> list[str]:
    volumes = _services()[name]["volumes"]
    assert isinstance(volumes, list)
    assert all(isinstance(item, str) for item in volumes)
    return volumes


def _endpoint(expr: str) -> str:
    if _VALUE.fullmatch(expr):
        return _default_of(expr)
    return expr


def _spec(
    host_var: str,
    host_default: str,
    env_var: str,
    container_default: str,
) -> str:
    return f"${{{host_var}:-{host_default}}}:${{{env_var}:-{container_default}}}:ro"


def test_compose_file_parses_and_account_snapshot_stays_one_file() -> None:
    services = _services()
    assert {"web", "n8n", "jobs", "worker", "account-snapshot"} <= set(services)
    writer = services["account-snapshot"]["volumes"]
    mount = _read_key_mount(writer)
    source, target, readonly = _bind(mount)
    assert readonly is True
    assert _endpoint(source) == "./secrets/binance-ed25519-prv.pem"
    assert _endpoint(target) != _SECRETS_TARGET
    assert _DIR_MOUNT not in writer


def test_web_mounts_three_key_files_and_not_the_secrets_directory() -> None:
    volumes = _volumes("web")
    assert _DIR_MOUNT not in volumes
    assert [item for item in volumes if "binance-trade" in item or "BINANCE_TRADE" in item] == []
    secret_mounts = []
    for item in volumes:
        source, target, readonly = _bind(item)
        assert _endpoint(source) != _SECRETS_DIR
        assert _endpoint(target) != _SECRETS_TARGET
        if _endpoint(source).startswith(f"{_SECRETS_DIR}/"):
            assert readonly is True
            secret_mounts.append(item)
    expected = [
        _spec(host_var, host_default, env_var, container_default)
        for host_var, host_default, env_var, container_default in _WEB_FILE_MOUNTS
    ]
    assert secret_mounts == expected
    env = _service_env(COMPOSE.read_text(encoding="utf-8"), "web")
    assert not any(key.startswith("BINANCE_TRADE_") for key in env)
    for host_var, host_default, env_var, container_default in _WEB_FILE_MOUNTS:
        source, target, readonly = _bind(_spec(host_var, host_default, env_var, container_default))
        assert readonly is True
        assert _endpoint(source) == host_default
        assert host_default.startswith(f"{_SECRETS_DIR}/")
        assert _VALUE.fullmatch(target).group(1) == env_var
        assert env[env_var].startswith(f"${{{env_var}:-")


def test_web_mount_targets_match_path_defaults_when_filled() -> None:
    """Empty host env fills each container path from the volume compose declares."""
    expected = {
        env_var: container_default
        for _host_var, _host_default, env_var, container_default in _WEB_FILE_MOUNTS
    }
    seen: dict[str, str] = {}
    mounts = [item for item in _volumes("web") if _endpoint(_bind(item)[0]).startswith(f"{_SECRETS_DIR}/")]
    assert len(mounts) == len(expected)
    for item in mounts:
        _source, target, readonly = _bind(item)
        assert readonly is True
        match = _VALUE.fullmatch(target)
        assert match is not None
        env_var = match.group(1)
        container_default = match.group(2)
        assert container_default == expected[env_var]
        assert _fill(target, {}) == expected[env_var]
        assert _fill(target, {env_var: container_default}) == container_default
        custom = f"/opt/jarvise/secrets/other-{env_var[-4:]}"
        assert _fill(target, {env_var: custom}) == custom
        seen[env_var] = _fill(target, {})
    assert seen == expected


def test_worker_and_jobs_still_mount_the_secrets_directory() -> None:
    text = COMPOSE.read_text(encoding="utf-8")
    for name in ("worker", "jobs"):
        assert _DIR_MOUNT in _volumes(name)
    jobs = _service_env(text, "jobs")
    assert "BINANCE_TRADE_PRIVATE_KEY_PATH" in jobs
    assert jobs["BINANCE_TRADE_PRIVATE_KEY_PATH"] == "${BINANCE_TRADE_PRIVATE_KEY_PATH:-}"
    web = _service_env(text, "web")
    assert "BINANCE_TRADE_PRIVATE_KEY_PATH" not in web


def test_n8n_has_no_repo_root_mount_and_drops_all_caps() -> None:
    services = _services()
    n8n = services["n8n"]
    assert n8n["cap_drop"] == ["ALL"]
    assert "cap_add" not in n8n
    assert n8n["security_opt"] == ["no-new-privileges:true"]
    assert "read_only" not in n8n
    assert "user" not in n8n
    env = _service_env(COMPOSE.read_text(encoding="utf-8"), "n8n")
    assert "JARVISE_ROOT" not in env
    volumes = _volumes("n8n")
    assert "./infra/n8n/workflows:/workflows:ro" in volumes
    for item in volumes:
        source, target, _readonly = _bind(item)
        assert _endpoint(source) not in _BARE_SOURCES
        assert "/host/jarvise" not in target
        assert _endpoint(source) != _SECRETS_DIR
        assert not _endpoint(source).startswith(f"{_SECRETS_DIR}/")
