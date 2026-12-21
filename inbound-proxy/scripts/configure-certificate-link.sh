#!/usr/bin/env bash

# This script checks if LetsEncrypt certificates are available
# and rewrites the symlink for the nginx certificates accordingly
echo "Configuring Certificate Folder"
if [ -f "$PROXY_LETSENCRYPT_PATH/privkey.pem" ]; then
  echo "LetsEncrypt is there. Rewriting symlink"
  ln -sTf $PROXY_LETSENCRYPT_PATH /certs/live
else
  echo "LetsEncrypt is NOT there. Rewriting symlink"
  ln -sTf /certs/dummy /certs/live
fi
