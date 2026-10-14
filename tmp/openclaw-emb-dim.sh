#!/usr/bin/env bash
set -euo pipefail
docker exec jarvise-openclaw-1 node <<'JS'
const fs = require("fs");
const d = JSON.parse(fs.readFileSync("/tmp/emb.json", "utf8"));
const row = d.data && d.data[0];
const e = row && row.embedding;
const dim = Array.isArray(e) ? e.length : typeof e;
console.log("dim", dim, "hasError", Boolean(d.error));
JS
