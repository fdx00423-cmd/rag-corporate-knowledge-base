#!/bin/sh
# Exercise the actual HTTP server and compare each entry bundle with its build output.
set -eu
base=http://127.0.0.1
root=/usr/share/nginx/html
tmp=$(mktemp -d)
trap 'rm -f "$tmp/index" "$tmp/asset"; rmdir "$tmp"' EXIT
wget -q -O "$tmp/index" "$base/"
cmp "$tmp/index" "$root/index.html"
assets=$(grep -oE '(src|href)="/assets/[^"]+"' "$tmp/index" | cut -d'"' -f2)
printf '%s\n' "$assets" | grep -qE '\.js$'
printf '%s\n' "$assets" | grep -qE '\.css$'
for path in $assets; do
    wget -q -O "$tmp/asset" "$base$path"
    cmp "$tmp/asset" "$root$path"
done
