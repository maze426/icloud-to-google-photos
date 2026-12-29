#!/bin/sh
set -eu
rsync -a --delete --chown=root:root --chmod=D755,F644 --exclude='.git' --exclude='.venv' --exclude='tests' --exclude='__pycache__' --exclude='.pytest_cache' ./ /opt/album-copy/
python3 -m venv /opt/album-copy/.venv
/opt/album-copy/.venv/bin/pip install -r /opt/album-copy/requirements.txt
install -m 644 deploy/album-copy.service /etc/systemd/system/album-copy.service
systemctl daemon-reload
systemctl enable --now album-copy.service
systemctl restart album-copy.service
