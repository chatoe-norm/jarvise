#!/usr/bin/env python3
"""Render the Hermes gateway config.yaml from the repo template and env.

Usage:
  render_hermes_config.py --output PATH [--template PATH] [--env-file PATH] [--force]

model.provider is "openrouter" and model.default is HERMES_MODEL. Each comes from
the environment first, then from --env-file (only these two names are read;
nothing else from that file is loaded or printed). HERMES_PROVIDER, when set,
must be "openrouter". platform_toolsets.cli stays "- web" followed by the
managed "# >>> jarvise-context-mcp (managed) cli >>>" block holding "- no_mcp":
hermes_config_toolsets.py refuses an empty cli (unsafe_toolset:cli) and the
gateway then crash-loops. The output is written atomically with mode 0600.
An existing output is kept unless --force, which first copies it to
PATH.bak-<UTC timestamp>. A symlink output is refused.

Exit 0 written, 1 refused (message names the variable or the path problem),
2 usage.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_TEMPLATE = ROOT / "config" / "hermes" / "config.yaml.template"
PROVIDER = "openrouter"
MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,199}$")
CLI_BLOCK = (
    "  cli:\n"
    "    - web\n"
    "# >>> jarvise-context-mcp (managed) cli >>>\n"
    "    - no_mcp\n"
    "# <<< jarvise-context-mcp (managed) cli <<<\n"
)
MODEL_LINE = re.compile(r'^  default: ""[^\n]*$', re.M)
PROVIDER_LINE = re.compile(r'^  provider: ""[^\n]*$', re.M)


class RenderError(Exception):
    pass


def _env_file_value(path: Path | None, name: str) -> str | None:
    if path is None or not path.is_file():
        return None
    found: str | None = None
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        key, sep, value = line.partition("=")
        if sep and key.strip() == name:
            found = value.strip().strip("'\"")
    return found


def _setting(name: str, env_file: Path | None) -> str | None:
    if name in os.environ:
        return os.environ[name].strip()
    return _env_file_value(env_file, name)


def render(template_text: str, *, model: str | None, provider: str | None) -> str:
    if not model:
        raise RenderError("HERMES_MODEL is unset or empty")
    if not MODEL_RE.match(model):
        raise RenderError("HERMES_MODEL is not a plain model id")
    if provider not in (None, "", PROVIDER):
        raise RenderError("HERMES_PROVIDER must be openrouter")
    if len(MODEL_LINE.findall(template_text)) != 1 or len(PROVIDER_LINE.findall(template_text)) != 1:
        raise RenderError("template model block changed; update render_hermes_config.py")
    if template_text.count(CLI_BLOCK) != 1:
        raise RenderError("template platform_toolsets.cli is not '- web' plus the managed no_mcp block")
    out = MODEL_LINE.sub(f'  default: "{model}" # from HERMES_MODEL', template_text, count=1)
    out = PROVIDER_LINE.sub(f'  provider: "{PROVIDER}"', out, count=1)
    return out


def write_output(path: Path, text: str, *, force: bool) -> None:
    if path.is_symlink():
        raise RenderError("output path is a symlink")
    if path.exists():
        if not path.is_file():
            raise RenderError("output path is not a regular file")
        if not force:
            raise RenderError("output exists; pass --force to replace it")
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        backup = path.with_name(f"{path.name}.bak-{stamp}")
        shutil.copy2(path, backup)
        os.chmod(backup, 0o600)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Render Hermes config.yaml from env")
    parser.add_argument("--output", required=True)
    parser.add_argument("--template", default=str(DEFAULT_TEMPLATE))
    parser.add_argument("--env-file", default="")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args(argv)
    env_file = Path(args.env_file) if args.env_file else None
    try:
        text = render(
            Path(args.template).read_text(encoding="utf-8"),
            model=_setting("HERMES_MODEL", env_file),
            provider=_setting("HERMES_PROVIDER", env_file),
        )
        write_output(Path(args.output), text, force=args.force)
    except (RenderError, OSError) as exc:
        detail = str(exc) if isinstance(exc, RenderError) else type(exc).__name__
        print(f"render_hermes_config: refused: {detail}", file=sys.stderr)
        return 1
    print("render_hermes_config: wrote config.yaml (provider openrouter, model from HERMES_MODEL)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
