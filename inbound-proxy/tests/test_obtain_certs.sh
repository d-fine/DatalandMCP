#!/usr/bin/env bash
# Tests when scripts/obtain-letsencrypt-certs.sh requests a certificate. Runs the script against a temporary
# directory tree with stubbed certbot / curl, so it needs neither docker nor network.
set -uo pipefail

script_dir="$(cd "$(dirname "$0")/.." && pwd)"
failures=0

run_case() { # name, expected (request|renew), setup function
  local name="$1" expected="$2" setup="$3" tmp
  tmp="$(mktemp -d)"
  mkdir -p "$tmp/bin" "$tmp/le/live" "$tmp/scripts" "$tmp/custom"
  printf '#!/bin/sh\necho "$@" >> "%s/certbot.log"\n' "$tmp" > "$tmp/bin/certbot"
  printf '#!/bin/sh\necho UP\n' > "$tmp/bin/curl"
  printf '#!/bin/sh\necho reload >> "%s/reload.log"\n' "$tmp" > "$tmp/scripts/reload-certificates.sh"
  printf '#!/bin/sh\necho renew >> "%s/renew.log"\n' "$tmp" > "$tmp/scripts/renew-certificates.sh"
  chmod +x "$tmp"/bin/* "$tmp"/scripts/*
  rmdir "$tmp/le/live"   # each case decides what exists
  "$setup" "$tmp"

  # Same script, with the absolute container paths pointed into the temporary tree
  sed -e "s#/etc/letsencrypt#$tmp/le#g" -e "s#/certs/custom#$tmp/custom#g" -e "s#/scripts/#$tmp/scripts/#g" \
      -e "s#/var/www/certbot#$tmp/www#g" "$script_dir/scripts/obtain-letsencrypt-certs.sh" > "$tmp/run.sh"
  PATH="$tmp/bin:$PATH" PROXY_LETSENCRYPT_PATH="$tmp/le/live/mcp.example.com" \
    PROXY_LETSENCRYPT_ARGS="-d mcp.example.com" bash "$tmp/run.sh" > "$tmp/out.log" 2>&1

  local actual="none"
  [ -f "$tmp/certbot.log" ] && actual="request"
  [ -f "$tmp/renew.log" ] && actual="renew"
  if [ "$actual" = "$expected" ]; then echo "PASS: $name"; else echo "FAIL: $name (expected $expected, got $actual)"; cat "$tmp/out.log"; failures=$((failures + 1)); fi
  if [ "$expected" = "request" ] && ! grep -q -- "-d mcp.example.com" "$tmp/certbot.log" 2>/dev/null; then
    echo "FAIL: $name (certbot not called with the configured arguments)"; failures=$((failures + 1))
  fi
  rm -rf "$tmp"
}

fresh_volume()        { :; }
cert_for_this_host()  { mkdir -p "$1/le/live/mcp.example.com" && touch "$1/le/live/mcp.example.com/privkey.pem"; }
cert_for_other_host() { mkdir -p "$1/le/live/old-test-host.example" && touch "$1/le/live/old-test-host.example/privkey.pem"; }
custom_certificate()  { touch "$1/custom/privkey.pem"; }

run_case "fresh volume requests a certificate"                                     request fresh_volume
run_case "certificate for the configured host is renewed, not requested again"    renew   cert_for_this_host
run_case "volume with a certificate of ANOTHER host name requests a new one"      request cert_for_other_host
run_case "custom certificate is respected"                                         renew   custom_certificate

[ "$failures" -eq 0 ] && echo "All certificate tests passed." || { echo "$failures failure(s)."; exit 1; }
