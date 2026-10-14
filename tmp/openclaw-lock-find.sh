#!/bin/bash
set -u
cd /opt/jarvise/data/openclaw
echo "=== STATE TREE ==="
find state tmp -maxdepth 3 -type f -printf '%TY-%Tm-%TdT%TH:%TM:%TS %s %p\n' | sort
echo "=== GREP MIGRATION LOCK (names) ==="
find . -path ./cache -prune -o -path ./npm -prune -o -type f -name '*migrat*' -print
echo "=== SMALL TEXT IN STATE ==="
find state -type f -size -20k -print
