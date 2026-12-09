#!/usr/bin/env bash
echo "Certbot obtained new certificate. Deploying..."
ln -sTf $RENEWED_LINEAGE /certs/live

echo "Done. Reloading NGINX"
nginx -s reload
