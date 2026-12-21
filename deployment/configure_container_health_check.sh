#!/usr/bin/env bash
set -euxo pipefail

loki_volume="$1"

# Move health check scripts and services to their destinations
sudo mv /tmp/health-check/healthCheck.sh /usr/local/bin/healthCheck.sh
sudo mv /tmp/health-check/health-check.service /etc/systemd/system/health-check.service
# Earlier deployments replaced Ubuntu's own logrotate units; restore them (the daily distribution timer suffices)
sudo rm -f /etc/systemd/system/logrotate.service /etc/systemd/system/logrotate.timer

# Configure environment file and logrotate settings
echo "LOKI_VOLUME=$loki_volume" | sudo tee "/etc/default/health-check" > /dev/null
sudo sed "s|\${LOKI_VOLUME}|$loki_volume|g" /tmp/health-check/health-check | sudo tee /etc/logrotate.d/health-check > /dev/null
sudo chown root:root /etc/logrotate.d/health-check
sudo chmod +x /usr/local/bin/healthCheck.sh

# Reload systemd manager configuration and enable services
sudo systemctl daemon-reload
sudo systemctl enable health-check.service
sudo systemctl enable logrotate.timer

# The health check log directory: written by the health check service (root), read by alloy (mounted read-only)
sudo mkdir -p "$loki_volume/health-check-log"
sudo chown root:root "$loki_volume/health-check-log"
sudo chmod 755 "$loki_volume/health-check-log"

echo "(Re-)Start Health Check for Docker Containers"
sudo systemctl restart health-check.service
sudo systemctl restart logrotate.timer