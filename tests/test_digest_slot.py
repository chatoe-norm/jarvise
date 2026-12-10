"""Missed-digest slot check. No network and no real Redis."""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from jarvise.digest_slot import evaluate_digest_slot
from jarvise.jobs import ROUTES, JobHandler

BANGKOK = ZoneInfo("Asia/Bangkok")
PUBLIC = {
    "ok",
    "slot",
    "slot_label",
    "file",
    "producer",
    "exists",
    "fire",
    "reason",
    "paper_only",
    "at_ms",
}


def bkk(year: int, month: int, day: int, hour: int, minute: int) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=BANGKOK)


class FakeRedis:
    def __init__(self, *, explode: bool = False) -> None:
        self.explode = explode
        self.store: dict[str, tuple[str, int | None]] = {}

    def set(self, name: str, value: str, nx: bool = False, ex: int | None = None) -> bool | None:
        if self.explode:
            raise ConnectionError("down")
        if nx and name in self.store:
            return None
        self.store[name] = (value, ex)
        return True


class _Handler(JobHandler):
    def __init__(self) -> None:
        self.command = "POST"
        self.path = "/jobs/digest-slot-check"
        self.headers: dict[str, str] = {}
        self.wfile = BytesIO()
        self._status: int | None = None

    def send_response(self, code: int, message: str | None = None) -> None:
        self._status = code

    def send_header(self, keyword: str, value: str) -> None:
        return

    def end_headers(self) -> None:
        return


@pytest.fixture(autouse=True)
def _clear_runtime_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.delenv("JARVISE_DIGEST_PRODUCER", raising=False)
    monkeypatch.delenv("JARVISE_JOBS_TOKEN", raising=False)
    monkeypatch.delenv("JARVISE_SHADOW_DIGEST_DIR", raising=False)


def _assert_public(body: dict[str, object], directory: Path) -> None:
    assert set(body) == PUBLIC
    blob = json.dumps(body)
    assert str(directory) not in blob
    assert body["paper_only"] is True
    assert body["ok"] is True
    assert isinstance(body["at_ms"], int)
    file_name = body["file"]
    assert isinstance(file_name, str)
    assert "/" not in file_name
    assert "\\" not in file_name


@pytest.mark.parametrize(
    ("at", "filename", "fire", "reason"),
    [
        pytest.param(bkk(2026, 12, 9, 7, 20), "2026-12-09-00.md", True, "claimed", id="07:20"),
        pytest.param(bkk(2026, 12, 9, 19, 20), "2026-12-09-12.md", True, "claimed", id="19:20"),
        pytest.param(bkk(2026, 12, 10, 7, 20), "2026-12-10-00.md", True, "claimed", id="next-morning"),
        pytest.param(
            datetime(2026, 12, 9, 0, 20, tzinfo=ZoneInfo("UTC")),
            "2026-12-09-00.md",
            True,
            "claimed",
            id="utc-07:20",
        ),
        pytest.param(
            bkk(2026, 12, 10, 0, 20), "2026-12-09-12.md", False, "outside_window", id="after-midnight"
        ),
        pytest.param(bkk(2026, 12, 9, 7, 14), "2026-12-09-00.md", False, "outside_window", id="14min"),
        pytest.param(bkk(2026, 12, 9, 7, 15), "2026-12-09-00.md", True, "claimed", id="15min"),
        pytest.param(bkk(2026, 12, 9, 9, 0), "2026-12-09-00.md", True, "claimed", id="120min"),
        pytest.param(bkk(2026, 12, 9, 9, 1), "2026-12-09-00.md", False, "outside_window", id="121min"),
    ],
)
def test_slot_math(tmp_path: Path, at: datetime, filename: str, fire: bool, reason: str) -> None:
    redis = FakeRedis()
    body = evaluate_digest_slot(now=at, directory=tmp_path, redis_client=redis)
    _assert_public(body, tmp_path)
    assert body["file"] == filename
    assert body["fire"] is fire
    assert body["reason"] == reason
    assert body["exists"] is False
    assert body["producer"] == "hermes"
    day = filename[:10]
    hour = "07" if filename.endswith("-00.md") else "19"
    assert body["slot"] == f"{day}T{hour}:00:00+07:00"
    assert body["slot_label"] == f"{day}T{hour}"
    key = f"jarvise:digest-backfill:{filename}"
    if fire:
        assert list(redis.store) == [key]
        assert redis.store[key][1] == 21600
    else:
        assert redis.store == {}


def test_missing_file_claims_once(tmp_path: Path) -> None:
    redis = FakeRedis()
    when = bkk(2026, 12, 9, 7, 20)
    first = evaluate_digest_slot(now=when, directory=tmp_path, redis_client=redis)
    second = evaluate_digest_slot(now=when, directory=tmp_path, redis_client=redis)
    assert first["fire"] is True and first["reason"] == "claimed"
    assert second["fire"] is False and second["reason"] == "already_claimed"
    assert list(redis.store) == ["jarvise:digest-backfill:2026-12-09-00.md"]
    _assert_public(second, tmp_path)


def test_zero_byte_file_counts_as_present(tmp_path: Path) -> None:
    (tmp_path / "2026-12-09-00.md").write_bytes(b"")
    body = evaluate_digest_slot(
        now=bkk(2026, 12, 9, 7, 20),
        directory=tmp_path,
        redis_client=FakeRedis(explode=True),
    )
    _assert_public(body, tmp_path)
    assert body["exists"] is True
    assert body["fire"] is False
    assert body["reason"] == "digest_present"


@pytest.mark.parametrize("raw", ["hermes", "HERMES", ""])
def test_hermes_producer_can_fire(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, raw: str) -> None:
    monkeypatch.setenv("JARVISE_DIGEST_PRODUCER", raw)
    body = evaluate_digest_slot(
        now=bkk(2026, 12, 9, 7, 20),
        directory=tmp_path,
        redis_client=FakeRedis(),
    )
    _assert_public(body, tmp_path)
    assert body["fire"] is True
    assert body["reason"] == "claimed"
    assert body["producer"] == "hermes"
    assert body["slot_label"] == "2026-12-09T07"
    assert body["file"] == "2026-12-09-00.md"


@pytest.mark.parametrize("raw", ["openclaw", "OPENCLAW", "nope", "pilot"])
def test_non_hermes_producer_is_noop(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, raw: str) -> None:
    monkeypatch.setenv("JARVISE_DIGEST_PRODUCER", raw)
    body = evaluate_digest_slot(
        now=bkk(2026, 12, 9, 7, 20),
        directory=tmp_path,
        redis_client=FakeRedis(explode=True),
    )
    _assert_public(body, tmp_path)
    assert body["fire"] is False
    assert body["reason"] == "producer_not_hermes"
    assert body["producer"] == "unknown"
    assert body["slot_label"] == "2026-12-09T07"


def test_recent_md_suppresses_fire(tmp_path: Path) -> None:
    now = bkk(2026, 12, 9, 7, 20)
    recent = tmp_path / "notes.md"
    recent.write_bytes(b"")
    stamp = now.timestamp() - 600
    os.utime(recent, (stamp, stamp))
    body = evaluate_digest_slot(now=now, directory=tmp_path, redis_client=FakeRedis(explode=True))
    _assert_public(body, tmp_path)
    assert body["exists"] is False
    assert body["fire"] is False
    assert body["reason"] == "recent_activity"


def test_md_older_than_10_minutes_can_fire(tmp_path: Path) -> None:
    now = bkk(2026, 12, 9, 7, 20)
    old = tmp_path / "notes.md"
    old.write_bytes(b"")
    stamp = now.timestamp() - 601
    os.utime(old, (stamp, stamp))
    redis = FakeRedis()
    body = evaluate_digest_slot(now=now, directory=tmp_path, redis_client=redis)
    assert body["fire"] is True
    assert body["reason"] == "claimed"
    assert redis.store


def test_recent_non_md_does_not_block(tmp_path: Path) -> None:
    now = bkk(2026, 12, 9, 7, 20)
    other = tmp_path / "notes.txt"
    other.write_bytes(b"")
    os.utime(other, (now.timestamp(), now.timestamp()))
    body = evaluate_digest_slot(now=now, directory=tmp_path, redis_client=FakeRedis())
    assert body["fire"] is True
    assert body["reason"] == "claimed"


def test_redis_errors_fail_closed(tmp_path: Path) -> None:
    body = evaluate_digest_slot(
        now=bkk(2026, 12, 9, 7, 20),
        directory=tmp_path,
        redis_client=FakeRedis(explode=True),
    )
    _assert_public(body, tmp_path)
    assert body["fire"] is False
    assert body["reason"] == "redis_unavailable"


def test_redis_missing_fails_closed(tmp_path: Path) -> None:
    body = evaluate_digest_slot(now=bkk(2026, 12, 9, 7, 20), directory=tmp_path)
    _assert_public(body, tmp_path)
    assert body["fire"] is False
    assert body["reason"] == "redis_unavailable"


def test_unreadable_digest_dir_fails_closed(tmp_path: Path) -> None:
    not_dir = tmp_path / "not-a-directory"
    not_dir.write_bytes(b"")
    redis = FakeRedis()
    body = evaluate_digest_slot(now=bkk(2026, 12, 9, 7, 20), directory=not_dir, redis_client=redis)
    _assert_public(body, not_dir)
    assert body["fire"] is False
    assert body["reason"] == "digest_unreadable"
    assert body["exists"] is False
    assert redis.store == {}


def test_route_is_registered_and_hides_secrets(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    assert ROUTES[("POST", "/jobs/digest-slot-check")] == "digest_slot_check"
    token = "jobs-token-SHOULD-NOT-LEAK"
    digest = tmp_path / "digest-dir-SHOULD-NOT-LEAK"
    digest.mkdir()
    secret_url = "redis://:redis-secret-SHOULD-NOT-LEAK@127.0.0.1:9/0"
    monkeypatch.setenv("JARVISE_JOBS_TOKEN", token)
    monkeypatch.setenv("JARVISE_SHADOW_DIGEST_DIR", str(digest))
    monkeypatch.setenv("REDIS_URL", secret_url)
    frozen = bkk(2026, 12, 9, 7, 20)
    monkeypatch.setattr("jarvise.digest_slot._clock", lambda: frozen)
    redis = FakeRedis()
    monkeypatch.setattr("jarvise.digest_slot._open_redis", lambda: redis)
    kill_calls: list[bool] = []

    def engaged() -> bool:
        kill_calls.append(True)
        return True

    monkeypatch.setattr("jarvise.jobs.kill_switch_engaged", engaged)

    denied = _Handler()
    denied._dispatch()
    denied_raw = denied.wfile.getvalue().decode()
    assert denied._status == 401
    assert json.loads(denied_raw) == {"ok": False, "error": "unauthorized"}
    assert token not in denied_raw
    assert "digest-dir-SHOULD-NOT-LEAK" not in denied_raw
    assert "redis-secret-SHOULD-NOT-LEAK" not in denied_raw

    allowed = _Handler()
    allowed.headers = {"X-Jarvise-Token": token}
    allowed._dispatch()
    raw = allowed.wfile.getvalue().decode()
    assert allowed._status == 200
    body = json.loads(raw)
    _assert_public(body, digest)
    assert body["fire"] is True
    assert body["file"] == "2026-12-09-00.md"
    assert body["slot_label"] == "2026-12-09T07"
    assert body["reason"] == "claimed"
    assert body["at_ms"] == int(frozen.timestamp() * 1000)
    assert token not in raw
    assert "digest-dir-SHOULD-NOT-LEAK" not in raw
    assert "redis-secret-SHOULD-NOT-LEAK" not in raw
    assert str(digest) not in raw
    assert secret_url not in raw
    assert kill_calls == []

    again = _Handler()
    again.headers = {"X-Jarvise-Token": token}
    again._dispatch()
    second = json.loads(again.wfile.getvalue())
    assert again._status == 200
    assert second["fire"] is False
    assert second["reason"] == "already_claimed"


def test_outside_window_does_not_claim(tmp_path: Path) -> None:
    """A check 14 minutes early must not claim, even with a sibling digest present."""
    now = bkk(2026, 12, 9, 7, 14)
    sibling = tmp_path / "2026-12-08-12.md"
    sibling.write_bytes(b"")
    os.utime(sibling, ((now - timedelta(hours=2)).timestamp(),) * 2)
    redis = FakeRedis(explode=True)
    body = evaluate_digest_slot(now=now, directory=tmp_path, redis_client=redis)
    assert body["reason"] == "outside_window"
    assert body["fire"] is False
    assert body["file"] == "2026-12-09-00.md"


def test_missing_digest_dir_is_absent_not_an_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from jarvise.ops_watch import digest_status
    from jarvise_context.news_sources import default_digest_dir, parse_digest_items_from_dir, read_digests
    from jarvise_paper.shadow_veto import digest_dir, newest_digest

    missing = tmp_path / "no-such-digests"
    body = evaluate_digest_slot(
        now=bkk(2026, 12, 9, 7, 20),
        directory=missing,
        redis_client=FakeRedis(),
    )
    assert body["fire"] is True
    assert body["exists"] is False
    assert body["reason"] == "claimed"
    status = digest_status(missing, now_s=1_700_000_000.0)
    assert status["digest_stale"] is True
    assert status["digest_newest"] is None
    assert read_digests(missing) == ([], "ยังไม่มีไดเจสต์")
    assert parse_digest_items_from_dir(missing) == []
    assert newest_digest(missing, as_of_ms=1_700_000_000_000) == (None, None, "")
    monkeypatch.delenv("JARVISE_NEWS_DIGEST_DIR", raising=False)
    monkeypatch.delenv("JARVISE_SHADOW_DIGEST_DIR", raising=False)
    assert default_digest_dir() == Path("data/hermes/digests")
    assert digest_dir() == Path("data/hermes/digests")


def test_digest_landing_during_claim_does_not_fire(tmp_path: Path) -> None:
    class LandingRedis(FakeRedis):
        def set(self, name: str, value: str, nx: bool = False, ex: int | None = None) -> bool | None:
            result = super().set(name, value, nx=nx, ex=ex)
            (tmp_path / "2026-12-09-00.md").write_text("# digest\n", encoding="utf-8")
            return result

    body = evaluate_digest_slot(now=bkk(2026, 12, 9, 7, 20), directory=tmp_path, redis_client=LandingRedis())
    assert body["fire"] is False and body["reason"] == "digest_present"
    assert body["exists"] is True
