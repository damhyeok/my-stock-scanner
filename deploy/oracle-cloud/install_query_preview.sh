#!/usr/bin/env bash
set -euo pipefail
cd /home/ubuntu/my-stock-scanner
# Separate environment: never alter the analysis .venv or its requirements.
if [ ! -x /home/ubuntu/stock-query-preview-venv/bin/python ]; then
  python3 -m venv /home/ubuntu/stock-query-preview-venv
fi
/home/ubuntu/stock-query-preview-venv/bin/python -m pip install -r query_preview/requirements.txt httpx==0.27.2
/home/ubuntu/stock-query-preview-venv/bin/python -m unittest discover -s tests -p test_query_preview.py -v
mkdir -p /home/ubuntu/.local/bin
# Official Cloudflare release; pinned and hash verified before execution.
curl -fsSL --max-time 120 https://github.com/cloudflare/cloudflared/releases/download/2026.11.2/cloudflared-linux-amd64 -o /home/ubuntu/.local/bin/cloudflared-query-preview.download
printf '%s  %s\n' 56f13335143ec0e22772963290683a84a04114a35ec64cbc794a4d39ff9bb8cf /home/ubuntu/.local/bin/cloudflared-query-preview.download | sha256sum -c -
install -m 755 /home/ubuntu/.local/bin/cloudflared-query-preview.download /home/ubuntu/.local/bin/cloudflared
sudo install -m 644 deploy/oracle-cloud/query-preview.service /etc/systemd/system/query-preview.service
sudo install -m 644 deploy/oracle-cloud/query-preview-tunnel.service /etc/systemd/system/query-preview-tunnel.service
sudo systemctl daemon-reload
sudo systemctl restart query-preview.service query-preview-tunnel.service
sudo systemctl is-active query-preview.service query-preview-tunnel.service
# Deliberately not enabled for boot: this is an ephemeral synthetic preview.
