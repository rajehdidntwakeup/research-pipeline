"""Start and stop this checkout's loopback UI without relying on PID reuse."""

import argparse
import contextlib
import errno
import http.client
import json
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path


DEFAULT_PORT = 8765
HOST = "127.0.0.1"


@contextlib.contextmanager
def controller_lock(directory):
    """Serialize lifecycle changes across consoles, including first-time setup."""
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (directory / "control.lock").open("a+b") as handle:
        if os.name == "nt":
            import msvcrt

            if handle.seek(0, os.SEEK_END) == 0:
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
            acquire = lambda: msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            acquire = lambda: fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            acquire()
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise ValueError("Another UI start or stop is in progress. Try again shortly.") from exc
            raise
        yield


def request(port, path, *, headers=None, payload=None):
    connection = http.client.HTTPConnection(HOST, port, timeout=3)
    try:
        connection.request("GET" if payload is None else "POST", path,
                           body=None if payload is None else json.dumps(payload),
                           headers=headers or {})
        response = connection.getresponse()
        data = response.read(8192)
        try:
            body = json.loads(data)
        except (UnicodeError, ValueError):
            body = {}
        return response.status, body if isinstance(body, dict) else {}
    finally:
        connection.close()


def matching_server(state):
    try:
        status, body = request(state["port"], "/api/health")
    except ConnectionRefusedError:
        return None
    if status == 200 and body.get("service") == "research-pipeline" and body.get("instance") == state["instance"]:
        return body
    return None


def load_state(path):
    if not path.is_file():
        return None
    try:
        state = json.loads(path.read_bytes())
        if (isinstance(state, dict) and type(state.get("port")) is int
                and 1 <= state["port"] <= 65535
                and all(isinstance(state.get(k), str) and state[k] for k in ("token", "instance"))):
            return state
    except (ValueError, UnicodeError):
        pass
    raise ValueError(f"Unreadable UI state at {path}. Check the server log before replacing this file.")


def save_state(path, state):
    # Temporary files are owner-only on POSIX. The token never enters command arguments.
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        scratch = Path(handle.name)
        try:
            handle.write(json.dumps(state).encode("utf-8"))
        except BaseException:
            handle.close()
            scratch.unlink(missing_ok=True)
            raise
    try:
        scratch.replace(path)
    finally:
        scratch.unlink(missing_ok=True)


def project_python(root):
    python = root / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if not python.exists():
        if sys.version_info < (3, 12):
            raise ValueError("Install Python 3.12 or newer, then run the start script again.")
        subprocess.run([sys.executable, "-m", "venv", str(root / ".venv")], cwd=root, check=True)
    check = subprocess.run(
        [str(python), "-c", "from importlib.metadata import version; "
         "version('research-pipeline'); import pipeline.web"],
        cwd=root, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    if check.returncode:
        subprocess.run([str(python), "-m", "pip", "install", "-e", "."], cwd=root, check=True)
    return python


def start(root, state_path, port):
    state = load_state(state_path)
    if state and matching_server(state):
        if port is not None and port != state["port"]:
            raise ValueError(f"UI already runs on port {state['port']}. Stop it before changing ports.")
        print(f"Research Pipeline is running at http://{HOST}:{state['port']}")
        return
    port = port or DEFAULT_PORT
    with socket.socket() as probe:
        if os.name == "nt":
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind((HOST, port))
        except OSError as exc:
            raise ValueError(f"Port {port} is unavailable. Choose another port.") from exc
    python = project_python(root)
    state = {"instance": secrets.token_hex(16), "token": secrets.token_urlsafe(32), "port": port}
    env = {**os.environ, "RP_UI_CONTROL_TOKEN": state["token"], "RP_UI_INSTANCE": state["instance"],
           "PYTHONPATH": str(root / "src"), "PYTHONUNBUFFERED": "1"}
    options = {"start_new_session": True} if os.name != "nt" else {
        "creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP,
    }
    log = state_path.parent / "server.log"
    save_state(state_path, state)
    with log.open("ab") as stream:
        process = subprocess.Popen(
            [str(python), "-m", "pipeline.web", "--root", str(root), "--port", str(port)],
            cwd=root, env=env, stdin=subprocess.DEVNULL, stdout=stream, stderr=subprocess.STDOUT,
            **options,
        )
    try:
        deadline = time.monotonic() + 30
        while process.poll() is None and time.monotonic() < deadline:
            if matching_server(state):
                print(f"Research Pipeline is running at http://{HOST}:{port}")
                return
            time.sleep(0.15)
        raise ValueError(f"UI failed to start. See {log}")
    except BaseException:
        # This handle belongs to the child just created, never to a stored PID.
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=10)
        state_path.unlink(missing_ok=True)
        raise


def stop(state_path):
    state = load_state(state_path)
    server = matching_server(state) if state else None
    if server:
        port = state["port"]
        with contextlib.ExitStack() as cleanup:
            if os.name == "nt":
                # Windows keeps server.log locked until interpreter teardown ends.
                # Open a wait-only handle while the matching service is still alive.
                import _winapi

                handle = _winapi.OpenProcess(_winapi.SYNCHRONIZE, False, server["pid"])
                cleanup.callback(_winapi.CloseHandle, handle)
            status, body = request(port, "/api/shutdown", headers={
                "Authorization": f"Bearer {state['token']}", "Content-Type": "application/json",
                "X-RP-Request": "1", "Origin": f"http://{HOST}:{port}",
            }, payload={"instance": state["instance"]})
            if status != 202:
                raise ValueError(body.get("error") or f"UI rejected shutdown (HTTP {status}).")
            if os.name == "nt":
                if _winapi.WaitForSingleObject(handle, 10000) != _winapi.WAIT_OBJECT_0:
                    raise ValueError("UI accepted shutdown but is still running. State retained.")
            else:
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    try:
                        if not matching_server(state):
                            break
                    except (ConnectionResetError, http.client.RemoteDisconnected):
                        break
                    time.sleep(0.15)
                else:
                    raise ValueError("UI accepted shutdown but is still running. State retained.")
    state_path.unlink(missing_ok=True)
    print("Research Pipeline UI is stopped.")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Manage the local research pipeline UI")
    parser.add_argument("action", choices=("start", "stop"))
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--port", type=int)
    args = parser.parse_args(argv)
    if args.port is not None and not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    root = args.root.resolve()
    directory = root / ".rp" / "ui"
    try:
        with controller_lock(directory):
            if args.action == "start":
                start(root, directory / "state.json", args.port)
            else:
                stop(directory / "state.json")
    except (OSError, ValueError, http.client.HTTPException, subprocess.SubprocessError) as exc:
        print(f"Research Pipeline UI: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
