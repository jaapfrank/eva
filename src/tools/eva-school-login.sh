#!/bin/sh
# Open only the separate local profile. Authentication is manual.
set -eu
umask 077
dir="$HOME/.local/share/eva-school"
test -d "$dir/profile" && test ! -L "$dir/profile"
bin=$("$dir/env/bin/python" -I -c 'from playwright.sync_api import sync_playwright
with sync_playwright() as pw: print(pw.chromium.executable_path)')
exec "$bin" --user-data-dir="$dir/profile" --no-first-run --no-default-browser-check --disable-sync --disable-save-password-bubble --disable-background-networking --disable-breakpad --disable-crash-reporter https://somtoday.nl/
