#!/usr/bin/env python3
"""Patch pinned Hermes v0.23.4 so /v1/runs reports the served runtime.

Run with the image interpreter against the Hermes tree::

    /opt/hermes/.venv/bin/python hermes_runtime_identity_patch.py /opt/hermes

The default root is ``/opt/hermes``. The helper module
``gateway/jarvise_runtime_identity.py`` must already be in that tree (the
image COPY puts it there). Its bytes are pinned. A mismatch exits non-zero
before any Hermes file is opened for write.

Every edited file has a pinned pre-image SHA256 (the v0.23.4 digest) and a
pinned post-image SHA256. The script reads every target and the helper
first.

* All files already match the post-image digests, and each contains the
  marker ``# JARVISE-PATCH runtime-identity`` once: exit 0, no writes.
* Any file matches neither digest, or the tree is a mix of pre-image and
  post-image: exit 1, no writes.
* A target is missing: exit 1, no writes.
* Every file matches the pre-image, but an anchor matches a count other
  than one: exit 1, no writes.
* Otherwise the anchors are replaced, each file's owner and mode are
  restored, and the post-image digest is checked before the rename.

Bytecode: ``py_compile`` writes into a temporary directory, not beside the
module. ``__pycache__`` entries for the edited modules and the helper are
then deleted, so a root-owned ``.pyc`` from the build cannot shadow the
patched source. The runtime user regenerates bytecode on import when the
directory is writable.

Idempotency is the post-image digest check above. A second run does not
apply the anchors again.

``runs_idempotency.db`` is not edited. Admission runs resolve through
``run_projection``; ``_durable_run_status`` returns that canonical body and
does not read the idempotency store. The store is only the fallback when
no admission row exists.
"""

from __future__ import annotations

import hashlib
import os
import py_compile
import stat
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

MARKER = "# JARVISE-PATCH runtime-identity"
HELPER_REL = "gateway/jarvise_runtime_identity.py"

# Filled after the helper and the replacement texts are frozen.
HELPER_SHA256 = "061473dc50a92df0efbd9efea629aabdb79b93ea3d673d19ab2e603b9f7afb9b"

SETTLE_OLD = '''def _settle_api_runtime_lock(agent, result, captured):
    """A confirmed API model lock settles only on the runtime it named (main's
    ``_finish_turn_result``): the served runtime rides the usage, a mismatch fails the turn."""
    from gateway.session_api_turn import api_runtime_locked
    api = api_runtime_locked()
    if api is None or not isinstance(result, dict):
        return
    settings = api['settings']
    try:
        captured['usage']['runtime'] = api['adapter']._turn_runtime_metadata(
            agent, route=settings.get('route'), requested_runtime=settings.get('requested_runtime'),
            route_source=settings.get('route_source') or '', confirmed_runtime_lock=True)
    except RuntimeError as exc:
        result.update(final_response='', failed=True, completed=False, error=str(exc))
'''

SETTLE_NEW = '''def _settle_api_runtime_lock(agent, result, captured):
    """A confirmed API model lock settles only on the runtime it named (main's
    ``_finish_turn_result``): the served runtime rides the usage, a mismatch fails the turn."""
    from gateway.session_api_turn import api_execution, api_runtime_locked
    api = api_runtime_locked()
    if not isinstance(result, dict):
        return
    if api is None:
        # JARVISE-PATCH runtime-identity: unlocked admission records the served pair only.
        from gateway.jarvise_runtime_identity import record_unlocked_served_runtime
        record_unlocked_served_runtime(agent, captured, api_execution.get())
        return
    settings = api['settings']
    try:
        captured['usage']['runtime'] = api['adapter']._turn_runtime_metadata(
            agent, route=settings.get('route'), requested_runtime=settings.get('requested_runtime'),
            route_source=settings.get('route_source') or '', confirmed_runtime_lock=True)
    except RuntimeError as exc:
        result.update(final_response='', failed=True, completed=False, error=str(exc))
'''

DURABLE_OLD = """        # The documented poll shape: the canonical projection decides status/output/usage; the
        # retained run record still names the object, the requested model and the served runtime.
        retained = self._run_statuses.get(run_id) or {}
        return {"object": "hermes.run", **{key: retained[key] for key in ("model", "runtime", "created_at")
                                           if key in retained}, **canonical}
"""

DURABLE_NEW = """        # The documented poll shape: the canonical projection decides status/output/usage; the
        # retained run record still names the object and the requested model.
        # JARVISE-PATCH runtime-identity: blank in-memory runtime must not hide persisted usage.
        # Admission polls return above the runs_idempotency.db fallback; that store is not this path.
        retained = self._run_statuses.get(run_id) or {}
        from gateway.jarvise_runtime_identity import select_durable_runtime
        kept = {key: retained[key] for key in ("model", "created_at") if key in retained}
        body = {"object": "hermes.run", **kept, **canonical}
        runtime = select_durable_runtime(
            retained.get("runtime") if "runtime" in retained else None,
            canonical.get("usage") if isinstance(canonical, dict) else None,
            self._sanitize_runtime_metadata,
        )
        if runtime is not None:
            body["runtime"] = runtime
        return body
"""

RESULTS_OLD = """    # Compact before redacting, so the walk covers this turn's output, not every earlier turn.
    from session_rules.results import compact_result
    return outcome, _redacted(compact_result(result, user_message=row['payload'].get('text')))
"""

RESULTS_NEW = """    # Compact before redacting, so the walk covers this turn's output, not every earlier turn.
    from session_rules.results import compact_result
    # JARVISE-PATCH runtime-identity: keep a served usage runtime if compaction drops it.
    from gateway.jarvise_runtime_identity import restore_persisted_runtime
    usage_before = result.get('usage') if isinstance(result, dict) else None
    compacted = compact_result(result, user_message=row['payload'].get('text'))
    return outcome, _redacted(restore_persisted_runtime(compacted, usage_before))
"""


@dataclass(frozen=True)
class FilePatch:
    pre: str
    post: str
    old: str
    new: str


@dataclass(frozen=True)
class Manifest:
    helper_rel: str
    helper_sha256: str
    files: dict[str, FilePatch]


class PatchError(Exception):
    """The tree was not modified, or a write could not be finished safely."""


PINNED = Manifest(
    helper_rel=HELPER_REL,
    helper_sha256=HELPER_SHA256,
    files={
        "gateway/run_turn_runner.py": FilePatch(
            pre="3843440af2cd02c925e6adebd093090d35dbec5df79d8bb627d4f60960da2c97",
            post="5b439785aa64aad5993c5dd41670d7b48b43bc353db6cd9fca9c00d3e091939b",
            old=SETTLE_OLD,
            new=SETTLE_NEW,
        ),
        "gateway/platforms/api_server_runs.py": FilePatch(
            pre="7c9aaa09ff637a2519fdb379a6bc0d26ccfa20f0562084171f9f51e755359b02",
            post="b6f97817640e1058ee6dc0474deea4a073cb7eefe0fd57f437378b939f10f66f",
            old=DURABLE_OLD,
            new=DURABLE_NEW,
        ),
        "gateway/session_results.py": FilePatch(
            pre="577b7dad0ccecfd1fd004e9589d5b6c901724bae0df8cc84a8e2d2a58b0679bc",
            post="0e4f13206b54aca4b78bca5fc491bb037a2044ad309de839f9cc8510fe952c32",
            old=RESULTS_OLD,
            new=RESULTS_NEW,
        ),
    },
)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    return sha256_bytes(path.read_bytes())


def require_unique_anchor(text: str, old: str, label: str) -> None:
    count = text.count(old)
    if count != 1:
        raise PatchError(f"{label}: anchor matched {count} times, expected 1")


def apply_once(text: str, spec: FilePatch, label: str) -> str:
    require_unique_anchor(text, spec.old, label)
    updated = text.replace(spec.old, spec.new, 1)
    if updated.count(MARKER) != 1:
        raise PatchError(f"{label}: post-patch marker count is not 1")
    if spec.old in updated:
        raise PatchError(f"{label}: anchor still present after replacement")
    digest = sha256_bytes(updated.encode("utf-8"))
    if digest != spec.post:
        raise PatchError(f"{label}: replacement digest {digest} != pinned {spec.post}")
    return updated


def _read_targets(root: Path, manifest: Manifest) -> dict[str, bytes]:
    missing: list[str] = []
    found: dict[str, bytes] = {}
    for rel in manifest.files:
        path = root / rel
        if not path.is_file():
            missing.append(rel)
            continue
        found[rel] = path.read_bytes()
    if missing:
        raise PatchError("missing file: " + ", ".join(missing))
    return found


def _check_helper(root: Path, manifest: Manifest) -> None:
    path = root / manifest.helper_rel
    if not path.is_file():
        raise PatchError(f"missing helper: {manifest.helper_rel}")
    digest = sha256_file(path)
    if digest != manifest.helper_sha256:
        raise PatchError(f"{manifest.helper_rel}: helper digest {digest} != pinned {manifest.helper_sha256}")


def _plan(root: Path, manifest: Manifest) -> dict[str, str] | None:
    """Return replacement texts, or None when the tree is already patched."""
    _check_helper(root, manifest)
    raw = _read_targets(root, manifest)
    states: dict[str, str] = {}
    texts: dict[str, str] = {}
    for rel, data in raw.items():
        try:
            text = data.decode("utf-8")
        except UnicodeError as exc:
            raise PatchError(f"{rel}: not utf-8") from exc
        texts[rel] = text
        states[rel] = sha256_bytes(data)
    post = [rel for rel, spec in manifest.files.items() if states[rel] == spec.post]
    pre = [rel for rel, spec in manifest.files.items() if states[rel] == spec.pre]
    unknown = [
        rel for rel, spec in manifest.files.items() if states[rel] != spec.pre and states[rel] != spec.post
    ]
    if unknown:
        detail = "; ".join(f"{rel}={states[rel]}" for rel in unknown)
        raise PatchError(f"hash mismatch (no writes): {detail}")
    if len(post) == len(manifest.files):
        for rel in manifest.files:
            if texts[rel].count(MARKER) != 1:
                raise PatchError(f"{rel}: patched digest matched but marker count is not 1")
        return None
    if post and pre:
        raise PatchError("partial patch (no writes): post=" + ",".join(post) + " pre=" + ",".join(pre))
    if len(pre) != len(manifest.files):
        raise PatchError("refusing to edit a tree that is not entirely the pinned pre-image")
    return {rel: apply_once(texts[rel], spec, rel) for rel, spec in manifest.files.items()}


def _write_all(root: Path, planned: dict[str, str]) -> None:
    staged: list[tuple[Path, Path, os.stat_result]] = []
    try:
        for rel, text in planned.items():
            path = root / rel
            tmp = path.with_name(path.name + ".jarvise-tmp")
            if tmp.exists():
                raise PatchError(f"refusing to clobber {tmp}")
            tmp.write_bytes(text.encode("utf-8"))
            staged.append((path, tmp, path.stat()))
        for path, tmp, st in staged:
            os.chmod(tmp, stat.S_IMODE(st.st_mode))
            try:
                os.chown(tmp, st.st_uid, st.st_gid)
            except OSError as exc:
                now = tmp.stat()
                if now.st_uid != st.st_uid or now.st_gid != st.st_gid:
                    raise PatchError(f"cannot restore owner of {path}: {exc}") from exc
        for path, tmp, _st in staged:
            os.replace(tmp, path)
    finally:
        # A temp that was renamed is already gone. Anything still here is a
        # write that did not land; drop it so a failed run leaves no sibling.
        for _path, tmp, _st in staged:
            if tmp.exists():
                tmp.unlink()


def _compile_and_drop_bytecode(root: Path, manifest: Manifest) -> None:
    paths = [root / rel for rel in manifest.files]
    paths.append(root / manifest.helper_rel)
    with tempfile.TemporaryDirectory(prefix="jarvise-hermes-pyc-") as tmp:
        folder = Path(tmp)
        for path in paths:
            py_compile.compile(
                str(path),
                cfile=str(folder / (path.name + ".pyc")),
                doraise=True,
            )
    for path in paths:
        cache = path.parent / "__pycache__"
        if not cache.is_dir():
            continue
        for pattern in (f"{path.stem}.*.pyc", f"{path.stem}.*.pyo", f"{path.stem}.pyc"):
            for item in cache.glob(pattern):
                item.unlink()


def _confirm_written(root: Path, manifest: Manifest) -> None:
    for rel, spec in manifest.files.items():
        path = root / rel
        digest = sha256_file(path)
        if digest != spec.post:
            raise PatchError(f"{rel}: wrote {digest}, pinned post-image is {spec.post}")
        if path.read_text(encoding="utf-8").count(MARKER) != 1:
            raise PatchError(f"{rel}: marker missing after write")


def execute(root: Path, manifest: Manifest | None = None) -> int:
    """Patch ``root``. Return 0, or 1 after printing a one-line error.

    A non-zero return means no target file was replaced, except when a crash
    lands between renames. Those renames happen only after every temp file
    has been written and checked.
    """
    chosen = PINNED if manifest is None else manifest
    try:
        if not root.is_dir():
            raise PatchError(f"not a directory: {root}")
        planned = _plan(root, chosen)
        if planned is None:
            print("hermes runtime identity patch: already applied")
            return 0
        _write_all(root, planned)
        _compile_and_drop_bytecode(root, chosen)
        _confirm_written(root, chosen)
    except PatchError as exc:
        print(f"hermes runtime identity patch: {exc}", file=sys.stderr)
        return 1
    except py_compile.PyCompileError as exc:
        print(f"hermes runtime identity patch: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"hermes runtime identity patch: {exc}", file=sys.stderr)
        return 1
    print("hermes runtime identity patch: updated " + ", ".join(chosen.files))
    return 0


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    root = Path(args[0] if args else "/opt/hermes")
    return execute(root, PINNED)


if __name__ == "__main__":
    sys.exit(main())
