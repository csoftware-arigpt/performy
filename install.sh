#!/usr/bin/env sh
set -eu

install -m 0755 performy-daemon /usr/local/bin/performy-daemon

if [ ! -f /etc/performy.conf ]; then
  install -m 0644 performy.conf.example /etc/performy.conf
fi

install -m 0644 systemd/performy.service /etc/systemd/system/performy.service
systemctl daemon-reload
systemctl enable --now performy.service
