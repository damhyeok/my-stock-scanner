#!/usr/bin/env bash
set -euo pipefail
cd /home/ubuntu/my-stock-scanner
if [ ! -x /home/ubuntu/stock-query-preview-venv/bin/python ]; then
  echo 'Missing isolated query virtualenv; do not use the production analysis environment.' >&2
  exit 1
fi
if [ ! -f /home/ubuntu/stock-query-private/private.env ]; then
  /home/ubuntu/stock-query-preview-venv/bin/python -m private_query.snapshot --directory /home/ubuntu/stock-query-private
fi
/home/ubuntu/stock-query-preview-venv/bin/python -m unittest discover -s tests -p test_private_query.py -v
sudo install -m 644 deploy/oracle-cloud/private-query-demo.service /etc/systemd/system/private-query-demo.service
sudo systemctl daemon-reload
sudo systemctl restart private-query-demo.service
sudo systemctl is-active private-query-demo.service
# Not enabled at boot and not connected to any public tunnel or listener.
