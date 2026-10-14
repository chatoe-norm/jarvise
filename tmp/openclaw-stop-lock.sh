#!/bin/bash
set -u
cd /opt/jarvise
date -u
docker update --restart=no jarvise-openclaw-1 >/dev/null
docker stop -t 90 jarvise-openclaw-1
echo stopped
date -u
echo "=== LOCK FILES ==="
find data/openclaw -iname '*lock*' -o -iname '*lease*' -o -iname '*migrat*' | head -50
echo "=== RECENT JSON/LOCK ==="
find data/openclaw -type f -mmin -30 -printf '%TY-%Tm-%TdT%TH:%TM:%TS %p\n' | head -40
