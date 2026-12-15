#!/usr/bin/env bash
# option pipefail does not work with bash in an nginx container
set -eux
echo "Getting Certificates after Boot"
while ! curl http://localhost/.well-known/d-statuscheck 2>/dev/null | grep -q UP; do
  echo "Waiting for NGINX to finish booting..."
  sleep 1;
done

# Request a certificate whenever there is none for the CONFIGURED host name. Checking only whether
# /etc/letsencrypt/live exists is not enough: after the host name changed (e.g. from a test name to the real one)
# the volume still contains the old certificate and the new name would stay on the dummy certificate forever.
if [ ! -f "$PROXY_LETSENCRYPT_PATH/privkey.pem" ] && [ ! -f "/certs/custom/privkey.pem" ]; then
  echo "Requesting LetsEncrypt certificates"
  mkdir -p /var/www/certbot && certbot certonly --non-interactive --webroot --webroot-path /var/www/certbot --agree-tos --preferred-challenges http $PROXY_LETSENCRYPT_ARGS
  /scripts/reload-certificates.sh
else
  echo "There already is a LetsEncrypt certificate for the configured host name or custom certificates have been provided. Renewing"
  /scripts/renew-certificates.sh
fi
