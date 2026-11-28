#!/bin/bash
# Safely add or replace one secret in /root/rsi.env without it ever appearing on screen or in shell history.
#   bash scripts/add_key.sh GROQ_API_KEY
set -e
name="$1"
[ -n "$name" ] || { echo "usage: bash scripts/add_key.sh NAME   (e.g. GROQ_API_KEY, MISTRAL_API_KEY, CEREBRAS_API_KEY, OPENROUTER_API_KEY)"; exit 1; }
read -r -s -p "Paste the value for $name (hidden), then press Enter: " val; echo
[ -n "$val" ] || { echo "nothing entered; aborted"; exit 1; }
f=/root/rsi.env
touch "$f"; chmod 600 "$f"
grep -v "^${name}=" "$f" > "$f.tmp" || true
printf '%s=%s\n' "$name" "$val" >> "$f.tmp"
mv "$f.tmp" "$f"; chmod 600 "$f"
unset val
echo "saved $name to $f (permissions 600)"
