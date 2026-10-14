#!/usr/bin/env bash
set -euo pipefail
echo "==== mounts ===="
docker inspect jarvise-openclaw-1 --format '{{range .Mounts}}{{.Source}} -> {{.Destination}}{{"\n"}}{{end}}'
echo "==== agent help ===="
docker exec jarvise-openclaw-1 openclaw agent --help 2>&1 | head -80
echo "==== memory index help ===="
docker exec jarvise-openclaw-1 openclaw memory index --help 2>&1 | head -40
echo "==== workshop help ===="
docker exec jarvise-openclaw-1 openclaw skills workshop --help 2>&1 | head -40
