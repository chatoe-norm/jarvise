"""Web and jobs must agree on the paper universe the Ops page edits."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _service_env(text: str, service: str) -> dict[str, str]:
    """`KEY=value` lines under one top-level compose service (no YAML dependency)."""
    match = re.search(rf"^  {service}:\n(.*?)(?=^  [a-z][\w-]*:\n|\Z)", text, re.M | re.S)
    assert match, f"service {service!r} not found in docker-compose.yml"
    env: dict[str, str] = {}
    for key, value in re.findall(r"^\s+- ([A-Z][A-Z0-9_]*)=(.*)$", match.group(1), re.M):
        env[key] = value.strip()
    return env


def test_web_and_jobs_share_paper_universe_env() -> None:
    text = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    web = _service_env(text, "web")
    jobs = _service_env(text, "jobs")
    for key in ("JARVISE_PAPER_UNIVERSE", "JARVISE_PAPER_TIMEFRAME"):
        assert key in web, f"web service is missing {key}"
        assert web[key] == jobs[key], f"{key} differs between web and jobs"


def test_jobs_receives_every_env_var_the_assist_reads() -> None:
    """Assist runs in jobs; a variable missing from compose silently reads as unset on the VPS."""
    pattern = re.compile(r"""(?:environ(?:\.get)?\(\s*|environ\[|getenv\(\s*)["']([A-Z][A-Z0-9_]*)["']""")
    read: set[str] = set()
    for path in (ROOT / "src" / "jarvise_assist").glob("*.py"):
        read.update(pattern.findall(path.read_text(encoding="utf-8")))
    assert "JARVISE_ASSIST_EXECUTE" in read
    assert "JARVISE_ASSIST_REDUCE" in read
    assert "JARVISE_ASSIST_CANCEL_OWNER" in read
    jobs = _service_env((ROOT / "docker-compose.yml").read_text(encoding="utf-8"), "jobs")
    missing = sorted(read - set(jobs))
    assert not missing, f"jobs service is missing {missing}"
    assert jobs.get("JARVISE_ASSIST_REDUCE") == "${JARVISE_ASSIST_REDUCE:-off}"
    assert jobs.get("JARVISE_ASSIST_CANCEL_OWNER") == "${JARVISE_ASSIST_CANCEL_OWNER:-off}"
    # bounded_int_env reads os.environ.get(name); the name is often a constant, not a literal.
    read |= _bounded_int_env_names(ROOT / "src" / "jarvise_assist")
    missing_bounded = sorted(read - set(jobs))
    assert not missing_bounded, f"jobs service is missing {missing_bounded}"


def _bounded_int_env_names(root: Path) -> set[str]:
    """Env names passed to bounded_int_env, including identifiers bound to string constants."""
    names: set[str] = set()
    call = re.compile(r"""bounded_int_env\(\s*(?:["']([A-Z][A-Z0-9_]*)["']|([A-Z][A-Z0-9_]*))""")
    const = re.compile(
        r"""^([A-Z][A-Z0-9_]*)\s*(?::[^=]+)?=\s*["']([A-Z][A-Z0-9_]*)["']""",
        re.M,
    )
    for path in root.glob("*.py"):
        text = path.read_text(encoding="utf-8")
        bound = dict(const.findall(text))
        for literal, ident in call.findall(text):
            if literal:
                names.add(literal)
            elif ident in bound:
                names.add(bound[ident])
    return names


def test_jobs_forwards_partner_reset_settings() -> None:
    """Epoch-reset knobs reach jobs with the code defaults. Web does not run the reset."""
    text = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    jobs = _service_env(text, "jobs")
    web = _service_env(text, "web")
    expected = {
        "JARVISE_PARTNER_RESET_NAV_SEED": "1.00",
        "JARVISE_PARTNER_RESET_TOLERANCE_USDT": "1.00",
        "JARVISE_PARTNER_RESET_BACKUP_MAX_AGE_MIN": "30",
        "JARVISE_PARTNER_RESET_MIN_INTERVAL_HOURS": "24",
        "JARVISE_PARTNER_RESET_REQUIRE_FLAT": "true",
        "JARVISE_PARTNER_RESET_RESTART_JOIN_CLOCK": "true",
        "JARVISE_PARTNER_RESET_ALLOW_NO_KYC": "false",
        "JARVISE_PARTNER_RESET_BACKUP_DIR": "",
        "JARVISE_PARTNER_RESET_REASON_MIN_CHARS": "10",
        "JARVISE_PARTNER_RETIRE_NAME_SUFFIX": "",
        "JARVISE_PARTNER_RETIRE_NAME_MAX_LEN": "24",
    }
    for key, default in expected.items():
        assert jobs[key] == f"${{{key}:-{default}}}"
        if key != "JARVISE_PARTNER_RETIRE_NAME_SUFFIX":
            assert key not in web


def test_jobs_forwards_owner_tx_bounds() -> None:
    """Owner hist/live age settings are forwarded with the code defaults."""
    from jarvise_assist.partner_owner_settings import (
        OWNER_HIST_MAX_LOOKBACK_DAYS_DEFAULT,
        OWNER_HIST_MAX_LOOKBACK_DAYS_ENV,
        OWNER_TX_MAX_AGE_HOURS_DEFAULT,
        OWNER_TX_MAX_AGE_HOURS_ENV,
    )

    found = _bounded_int_env_names(ROOT / "src" / "jarvise_assist")
    assert OWNER_TX_MAX_AGE_HOURS_ENV in found
    assert OWNER_HIST_MAX_LOOKBACK_DAYS_ENV in found
    jobs = _service_env((ROOT / "docker-compose.yml").read_text(encoding="utf-8"), "jobs")
    assert jobs[OWNER_TX_MAX_AGE_HOURS_ENV] == (
        f"${{{OWNER_TX_MAX_AGE_HOURS_ENV}:-{OWNER_TX_MAX_AGE_HOURS_DEFAULT}}}"
    )
    assert jobs[OWNER_HIST_MAX_LOOKBACK_DAYS_ENV] == (
        f"${{{OWNER_HIST_MAX_LOOKBACK_DAYS_ENV}:-{OWNER_HIST_MAX_LOOKBACK_DAYS_DEFAULT}}}"
    )
    assert OWNER_TX_MAX_AGE_HOURS_DEFAULT == 6
    assert OWNER_HIST_MAX_LOOKBACK_DAYS_DEFAULT == 30


def test_jobs_and_web_forward_venue_window_read_timeout() -> None:
    """The gate runs in jobs and web, so both receive the read-timeout default."""
    from jarvise_assist.venue_window import READ_TIMEOUT_DEFAULT_S, READ_TIMEOUT_ENV

    text = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    expected = f"${{{READ_TIMEOUT_ENV}:-{int(READ_TIMEOUT_DEFAULT_S)}}}"
    for service in ("jobs", "web"):
        env = _service_env(text, service)
        assert env[READ_TIMEOUT_ENV] == expected


def test_jobs_and_web_forward_assist_idea_caps_blank() -> None:
    """Empty compose default so a blank host value stays unset and the loader keeps 2."""
    text = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    prod = (ROOT / "docker-compose.prod.yml").read_text(encoding="utf-8")
    keys = ("JARVISE_ASSIST_MAX_OPEN_IDEAS", "JARVISE_QUICK_SAME_SIDE_CAP")
    for service in ("jobs", "web"):
        env = _service_env(text, service)
        for key in keys:
            assert env[key] == f"${{{key}:-}}"
            assert f"{key}:-2" not in text
    for key in keys:
        assert key not in prod
    infra = ROOT / "infra"
    if infra.is_dir():
        for path in infra.rglob("*"):
            if path.suffix not in {".yml", ".yaml"}:
                continue
            body = path.read_text(encoding="utf-8")
            for key in keys:
                assert key not in body, path


def test_web_and_jobs_forward_partner_username_settings() -> None:
    """Username settings reach web (/api/partner) and jobs (p add). Blank stays the code default."""
    from jarvise_assist.partner_username import (
        ALLOW_PENDING_ENV,
        CHARSET_ENV,
        COOLDOWN_HOURS_DEFAULT,
        COOLDOWN_HOURS_ENV,
        DEFAULT_CHARSET,
        DEFAULT_RESERVED,
        MAX_CHANGES_DEFAULT,
        MAX_CHANGES_ENV,
        MAX_LEN_DEFAULT,
        MAX_LEN_ENV,
        MIN_LEN_DEFAULT,
        MIN_LEN_ENV,
        RATE_LIMIT_DEFAULT,
        RATE_LIMIT_ENV,
        RATE_WINDOW_S_DEFAULT,
        RATE_WINDOW_S_ENV,
        RELEASE_HOLD_DAYS_DEFAULT,
        RELEASE_HOLD_DAYS_ENV,
        RESERVED_ENV,
        RETIRE_SUFFIX_ENV,
    )

    text = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    expected = {
        MIN_LEN_ENV: str(MIN_LEN_DEFAULT),
        MAX_LEN_ENV: str(MAX_LEN_DEFAULT),
        CHARSET_ENV: DEFAULT_CHARSET,
        MAX_CHANGES_ENV: str(MAX_CHANGES_DEFAULT),
        COOLDOWN_HOURS_ENV: str(COOLDOWN_HOURS_DEFAULT),
        ALLOW_PENDING_ENV: "true",
        RESERVED_ENV: DEFAULT_RESERVED,
        RELEASE_HOLD_DAYS_ENV: str(RELEASE_HOLD_DAYS_DEFAULT),
        RATE_LIMIT_ENV: str(RATE_LIMIT_DEFAULT),
        RATE_WINDOW_S_ENV: str(RATE_WINDOW_S_DEFAULT),
    }
    assert "$" not in DEFAULT_CHARSET
    for service in ("web", "jobs"):
        env = _service_env(text, service)
        for key, default in expected.items():
            assert env[key] == f"${{{key}:-{default}}}", f"{service} {key}"
            assert not env[key].endswith(":-}")
    worker = _service_env(text, "worker")
    for key in expected:
        assert key not in worker
    # Same blank default on web and jobs. An empty value keeps the code fallback.
    form = f"${{{RETIRE_SUFFIX_ENV}:-}}"
    web = _service_env(text, "web")
    jobs = _service_env(text, "jobs")
    assert web[RETIRE_SUFFIX_ENV] == form
    assert jobs[RETIRE_SUFFIX_ENV] == form
    assert RETIRE_SUFFIX_ENV not in worker


def test_assist_trade_key_env_is_jobs_only() -> None:
    """Futures assist trade key must not be forwarded into the web container."""
    trade_keys = (
        "BINANCE_TRADE_API_KEY",
        "BINANCE_TRADE_API_SECRET",
        "BINANCE_TRADE_PRIVATE_KEY_PATH",
        "BINANCE_TRADE_PRIVATE_KEY_PASSPHRASE",
    )
    text = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    web = _service_env(text, "web")
    jobs = _service_env(text, "jobs")
    for key in trade_keys:
        assert key in jobs, f"jobs service is missing {key}"
        assert key not in web, f"web service must not receive {key}"


def test_market_scan_settings_are_jobs_only_and_off_by_default():
    text = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    jobs = _service_env(text, "jobs")
    web = _service_env(text, "web")
    worker = _service_env(text, "worker")
    for key, default in {
        "JARVISE_ASSIST_MARKET_SCAN": "off",
        "JARVISE_ASSIST_SCAN_TOP_N": "40",
        "JARVISE_QUICK_SCAN": "off",
    }.items():
        assert jobs[key] == f"${{{key}:-{default}}}"
        assert key not in web and key not in worker


def test_jobs_forwards_quick_guard_with_read_only_default() -> None:
    text = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert _service_env(text, "jobs")["JARVISE_QUICK_GUARD"] == "${JARVISE_QUICK_GUARD:-alert}"
    assert "JARVISE_QUICK_GUARD" not in _service_env(text, "web")
