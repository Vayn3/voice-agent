"""Manage the project-local MySQL installed in the active Conda environment."""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pymysql

ROOT = Path(__file__).resolve().parents[1]
DATADIR = ROOT / "data" / "mysql"
SOCKET = str(DATADIR / "mysql.sock")
LOG = ROOT / "data" / "mysql.log"


def _binary(name: str) -> str | None:
    candidate = Path(sys.executable).parent / name
    return str(candidate) if candidate.exists() else shutil.which(name)


def _connect(password: str | None = None):
    return pymysql.connect(
        unix_socket=SOCKET,
        user=os.getenv("VOICE_TA_DB_USER", "root"),
        password=os.getenv("VOICE_TA_DB_PASSWORD", "root") if password is None else password,
        connect_timeout=2,
        autocommit=True,
    )


def ensure_mysql() -> None:
    port = int(os.getenv("VOICE_TA_DB_PORT", "3306"))
    try:
        with _connect():
            return
    except pymysql.MySQLError:
        pass
    # An independently managed MySQL is also supported.
    try:
        with pymysql.connect(
            host=os.getenv("VOICE_TA_DB_HOST", "127.0.0.1"),
            port=port,
            user=os.getenv("VOICE_TA_DB_USER", "root"),
            password=os.getenv("VOICE_TA_DB_PASSWORD", "root"),
            connect_timeout=2,
        ):
            return
    except pymysql.MySQLError:
        pass
    mysqld = _binary("mysqld")
    if not mysqld:
        raise RuntimeError("MySQL unavailable; activate voiceTA or install environment.yml.")
    DATADIR.mkdir(parents=True, exist_ok=True)
    fresh = not (DATADIR / "mysql").exists()
    common = [mysqld, "--no-defaults", f"--basedir={Path(mysqld).parent.parent}",
              f"--datadir={DATADIR}", f"--socket={SOCKET}"]
    if fresh:
        with LOG.open("a") as log:
            subprocess.run(common + ["--initialize-insecure"], stdout=log,
                           stderr=subprocess.STDOUT, check=True)
    with LOG.open("a") as log:
        process = subprocess.Popen(
            common + ["--bind-address=127.0.0.1", f"--port={port}", "--mysqlx=OFF",
                      "--character-set-server=utf8mb4", "--collation-server=utf8mb4_unicode_ci",
                      f"--pid-file={DATADIR / 'mysqld.pid'}", f"--log-error={LOG}"],
            stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    for _ in range(60):
        if process.poll() is not None:
            raise RuntimeError(f"MySQL exited; inspect {LOG}")
        try:
            connection = _connect("" if fresh else None)
            with connection:
                if fresh:
                    with connection.cursor() as cursor:
                        cursor.execute("ALTER USER 'root'@'localhost' IDENTIFIED BY %s",
                                       (os.getenv("VOICE_TA_DB_PASSWORD", "root"),))
            print(f"MySQL ready at 127.0.0.1:{port}", flush=True)
            return
        except pymysql.MySQLError:
            time.sleep(1)
    raise RuntimeError(f"MySQL startup timed out; inspect {LOG}")


def stop_mysql() -> None:
    mysqladmin = _binary("mysqladmin")
    if not mysqladmin:
        raise RuntimeError("mysqladmin unavailable; activate voiceTA first.")
    env = os.environ.copy()
    env["MYSQL_PWD"] = os.getenv("VOICE_TA_DB_PASSWORD", "root")
    subprocess.run([mysqladmin, "--no-defaults", f"--socket={SOCKET}",
                    "-u", os.getenv("VOICE_TA_DB_USER", "root"), "shutdown"],
                   env=env, check=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stop", action="store_true")
    args = parser.parse_args()
    stop_mysql() if args.stop else ensure_mysql()
