#!/usr/bin/env python3
"""Serve the shared frontend from the Compose web service."""

import argparse
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path


VHOSTS = tuple(
    Path("/etc/nginx/sites-available") / name
    for name in ("padacha-app", "evotor-demo-probe", "koko.padacha.ru")
)
LEGACY_FRONTEND = """    location / {
        root /opt/padacha-evotor-probe/frontend;
        try_files $uri $uri/ /index.html;
        add_header Cache-Control "no-cache";
    }
"""
COMPOSE_FRONTEND = """    location / {
        proxy_pass http://127.0.0.1:8082;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto https;
    }
"""


def replacement(config):
    if config.count(COMPOSE_FRONTEND) == 1 and LEGACY_FRONTEND not in config:
        return config
    if config.count(LEGACY_FRONTEND) != 1 or COMPOSE_FRONTEND in config:
        raise ValueError("Не найден однозначный блок раздачи фронтенда")
    return config.replace(LEGACY_FRONTEND, COMPOSE_FRONTEND, 1)


def replace_config(path, contents):
    previous = path.stat()
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(contents)
            stream.flush()
            os.fchmod(stream.fileno(), previous.st_mode & 0o777)
            os.fchown(stream.fileno(), previous.st_uid, previous.st_gid)
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def reload_nginx():
    subprocess.run(["nginx", "-t"], check=True)
    subprocess.run(["systemctl", "reload", "nginx"], check=True)


def shared_orders(config):
    if "18766" not in config and "location ^~ /api/orders/" not in config:
        return config
    pattern = (
        r"(?m)^    location \^~ /api/orders/ \{\n"
        r"        proxy_pass http://127\.0\.0\.1:18766;\n"
        r"        proxy_set_header Host \$host;\n"
        r"(?:        proxy_set_header X-Real-IP \$remote_addr;\n)?"
        r"        proxy_set_header X-Forwarded-Proto https;\n"
        r"        proxy_read_timeout 30s;\n    \}\n"
    )
    updated, count = re.subn(pattern, "", config)
    if count != 1 or "18766" in updated or "location ~ ^/(api|admin|static|media)/" not in updated:
        raise ValueError("Не удалось однозначно определить маршруты заказов")
    return updated


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--shared-orders", action="store_true")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    changes = {}
    for path in VHOSTS:
        current = path.read_text(encoding="utf-8")
        updated = replacement(current)
        if args.shared_orders:
            updated = shared_orders(updated)
        if updated != current:
            changes[path] = (current, updated)

    if args.check:
        print("Изменится конфигураций:", len(changes))
        return

    for path in changes:
        with tempfile.NamedTemporaryFile(
            prefix=f"{path.name}-nginx-", suffix=".conf", dir="/var/backups", delete=False
        ) as stream:
            backup = Path(stream.name)
        shutil.copyfile(path, backup)
        print(f"Сохранена конфигурация nginx: {backup}", flush=True)

    applied = []
    try:
        for path, (_, updated) in changes.items():
            replace_config(path, updated)
            applied.append(path)
        reload_nginx()
    except (OSError, subprocess.CalledProcessError):
        for path in reversed(applied):
            replace_config(path, changes[path][0])
        if applied:
            reload_nginx()
        raise


if __name__ == "__main__":
    main()
