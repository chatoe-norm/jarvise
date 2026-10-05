from pathlib import Path

p = Path("/opt/jarvise/.env")
text = p.read_text(encoding="utf-8")
if not text.endswith("\n"):
    text += "\n"
wanted = {
    "JARVISE_PAPER_UNIVERSE": "paper_liquid",
    "JARVISE_INGEST_SYMBOLS": "BTCUSDT,ETHUSDT,SOLUSDT,BNBUSDT",
}
seen: set[str] = set()
out: list[str] = []
for line in text.splitlines(keepends=True):
    raw = line.lstrip("\ufeff")
    if raw.startswith("#") or "=" not in raw:
        out.append(line)
        continue
    key = raw.split("=", 1)[0].strip()
    if key in wanted:
        out.append(f"{key}={wanted[key]}\n")
        seen.add(key)
    else:
        out.append(line)
for key, val in wanted.items():
    if key not in seen:
        out.append(f"{key}={val}\n")
p.write_text("".join(out), encoding="utf-8")
print("updated", ",".join(sorted(wanted)))
