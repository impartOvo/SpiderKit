"""Start an isolated Windows OpenSearch ZIP for the archive PIT experiment."""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
from tempfile import TemporaryDirectory
import time
from uuid import uuid4

import httpx


def engine_identity(client: httpx.Client) -> dict:
    cluster = client.get("/")
    cluster.raise_for_status()
    info = cluster.json()
    nodes = client.get("/_nodes/_local/process")
    nodes.raise_for_status()
    (node_id, node), = nodes.json()["nodes"].items()
    if info["version"]["distribution"] != "opensearch":
        raise ValueError("The archive source is not an OpenSearch engine.")
    return {
        "version": info["version"]["number"], "build": info["version"]["build_hash"],
        "cluster": info["cluster_name"], "cluster_uuid": info["cluster_uuid"],
        "node": node_id, "pid": node["process"]["id"],
    }


def _loopback_ports() -> tuple[int, int]:
    with socket.socket() as http, socket.socket() as transport:
        http.bind(("127.0.0.1", 0))
        transport.bind(("127.0.0.1", 0))
        return http.getsockname()[1], transport.getsockname()[1]


def _configure(home: Path, runtime: Path, cluster: str, port: int, transport: int) -> Path:
    conf = runtime / "config"
    shutil.copytree(home / "config", conf)
    settings = {
        "cluster.name": cluster, "node.name": "archive-source",
        "path.data": str(runtime / "data"), "path.logs": str(runtime / "logs"),
        "network.host": "127.0.0.1", "http.host": "127.0.0.1", "http.port": port,
        "transport.host": "127.0.0.1", "transport.port": transport,
        "discovery.type": "single-node", "search.keep_alive_interval": "1s",
        "plugins.security.disabled": True, "action.auto_create_index": False,
    }
    lines = [f"{key}: {json.dumps(value)}\n" for key, value in settings.items()]
    (conf / "opensearch.yml").write_text("".join(lines), encoding="utf-8")
    jvm = conf / "jvm.options"
    options = jvm.read_text(encoding="utf-8").splitlines()
    options = [line for line in options if not line.startswith(("-Xms", "-Xmx"))]
    jvm.write_text("\n".join([*options, "-Xms768m", "-Xmx768m"]) + "\n", encoding="utf-8")
    return conf


@contextmanager
def run_engine(home: Path, console: Path):
    launcher = home.resolve() / "bin" / "opensearch.bat"
    if not launcher.is_file():
        raise ValueError("Provide the extracted official Windows OpenSearch distribution.")
    with TemporaryDirectory(prefix="spiderkit-pit-", ignore_cleanup_errors=True) as folder:
        port, transport = _loopback_ports()
        cluster = "spiderkit-archive-" + uuid4().hex[:8]
        config = _configure(home.resolve(), Path(folder), cluster, port, transport)
        environment = dict(os.environ)
        for override in ("OPENSEARCH_JAVA_OPTS", "JAVA_TOOL_OPTIONS", "_JAVA_OPTIONS", "JDK_JAVA_OPTIONS"):
            environment.pop(override, None)
        environment["OPENSEARCH_JAVA_HOME"] = str(home.resolve() / "jdk")
        environment["OPENSEARCH_PATH_CONF"] = str(config)
        origin = f"http://127.0.0.1:{port}"
        command = [os.environ.get("ComSpec", "cmd.exe"), "/d", "/c", "bin\\opensearch.bat"]

        with console.open("wb") as log, httpx.Client(
            base_url=origin, timeout=2, trust_env=False, follow_redirects=False
        ) as checker:
            process = subprocess.Popen(command, cwd=home.resolve(), env=environment, stdout=log, stderr=log,
                                       stdin=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
            try:
                ready = time.monotonic() + 110
                while time.monotonic() < ready and process.poll() is None:
                    try:
                        info = engine_identity(checker)
                    except httpx.HTTPError:
                        time.sleep(0.5)
                        continue
                    if info["cluster"] != cluster:
                        raise ValueError("Unexpected engine instance at the chosen loopback port.")
                    break
                else:
                    log.write(f"\nEngine launcher exit status: {process.poll()}\n".encode())
                    for detail in sorted((Path(folder) / "logs").glob("*.log")):
                        log.write(b"\n" + detail.read_bytes()[-16000:])
                    log.flush()
                    raise RuntimeError(f"OpenSearch did not start; see {console}.")
                yield origin, info
            finally:
                if process.poll() is None:
                    subprocess.run(["taskkill.exe", "/PID", str(process.pid), "/T", "/F"],
                                   capture_output=True, check=False, timeout=20, creationflags=subprocess.CREATE_NO_WINDOW)
                    process.wait(timeout=10)
                try:
                    checker.get("/")
                except httpx.TransportError:
                    pass
                else:
                    raise RuntimeError("The isolated search process still answers after teardown.")
