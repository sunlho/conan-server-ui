import argparse
import os
import signal
import subprocess
import sys
import time
from typing import List, Optional

from conans.server.launcher import ServerLauncher

from conan_server_ui.ui import attach_ui

_SUBCOMMANDS = frozenset({"start", "stop", "restart", "status", "run"})


def resolve_server_dir(server_dir: Optional[str] = None) -> str:
    chosen = server_dir or os.environ.get("CONAN_SERVER_HOME")
    if chosen:
        return os.path.abspath(os.path.expanduser(chosen))
    return os.path.join(os.path.expanduser("~"), ".conan_server")


def default_pid_file(server_dir: Optional[str] = None) -> str:
    return os.path.join(resolve_server_dir(server_dir), "conan_server_ui.pid")


def default_log_file(server_dir: Optional[str] = None) -> str:
    return os.path.join(resolve_server_dir(server_dir), "conan_server_ui.log")


def create_launcher(force_migration: bool = False, server_dir: Optional[str] = None):
    launcher = ServerLauncher(
        force_migration=force_migration,
        server_dir=server_dir or os.environ.get("CONAN_SERVER_HOME"),
    )
    attach_ui(launcher.server)
    return launcher


def _read_pid(pid_file: str) -> Optional[int]:
    if not os.path.isfile(pid_file):
        return None
    try:
        with open(pid_file, "r", encoding="utf-8") as f:
            raw = f.read().strip()
        return int(raw) if raw else None
    except (OSError, ValueError):
        return None


def _write_pid(pid_file: str, pid: int) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(pid_file)), exist_ok=True)
    with open(pid_file, "w", encoding="utf-8") as f:
        f.write(f"{pid}\n")


def _remove_pid(pid_file: str, expected_pid: Optional[int] = None) -> None:
    try:
        if expected_pid is not None and _read_pid(pid_file) != expected_pid:
            return
        if os.path.exists(pid_file):
            os.remove(pid_file)
    except OSError:
        pass


def _is_process_running(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        SYNCHRONIZE = 0x00100000
        WAIT_TIMEOUT = 0x00000102
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(SYNCHRONIZE, False, pid)
        if not handle:
            return False
        try:
            return kernel32.WaitForSingleObject(handle, 0) == WAIT_TIMEOUT
        finally:
            kernel32.CloseHandle(handle)
    else:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False
        # Ignore zombie processes on Linux
        stat_path = f"/proc/{pid}/stat"
        if os.path.isfile(stat_path):
            try:
                with open(stat_path, "r", encoding="utf-8", errors="ignore") as f:
                    data = f.read()
                rparen = data.rfind(")")
                if rparen != -1:
                    state = data[rparen + 2 : rparen + 3]
                    if state == "Z":
                        return False
            except OSError:
                pass
        return True


def _terminate_process(pid: int, force: bool = False) -> None:
    if os.name == "nt":
        import ctypes
        PROCESS_TERMINATE = 0x0001
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_TERMINATE, False, pid)
        if handle:
            try:
                kernel32.TerminateProcess(handle, 1)
            finally:
                kernel32.CloseHandle(handle)
    else:
        sig = signal.SIGKILL if force else signal.SIGTERM
        try:
            os.kill(pid, sig)
        except ProcessLookupError:
            pass


def _tail_file(path: str, max_lines: int = 15) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
        return "".join(lines[-max_lines:]).strip()
    except OSError:
        return ""


def _cmd_run(args) -> int:
    pid_file = args.pid_file
    own_pid = os.getpid()
    if pid_file:
        _write_pid(pid_file, own_pid)

    def _handle_signal(signum, frame):
        raise SystemExit(0)

    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_signal)

    try:
        launcher = create_launcher(force_migration=args.migrate, server_dir=args.server_dir)
        if not launcher.force_migration:
            run_kwargs = {"host": args.host}
            if args.port is not None:
                run_kwargs["port"] = args.port
            launcher.server.run(**run_kwargs)
        return 0
    except KeyboardInterrupt:
        return 0
    finally:
        if pid_file:
            _remove_pid(pid_file, expected_pid=own_pid)


def _cmd_start(args) -> int:
    if args.foreground:
        return _cmd_run(args)

    pid_file = args.pid_file or default_pid_file(args.server_dir)
    log_file = args.log_file or default_log_file(args.server_dir)

    existing_pid = _read_pid(pid_file)
    if existing_pid is not None:
        if _is_process_running(existing_pid):
            print(f"conan_server_ui is already running (PID {existing_pid}).")
            return 1
        _remove_pid(pid_file)

    os.makedirs(os.path.dirname(os.path.abspath(log_file)), exist_ok=True)
    os.makedirs(os.path.dirname(os.path.abspath(pid_file)), exist_ok=True)

    child_cmd = [sys.executable, "-m", "conan_server_ui.cli", "run", "--host", args.host, "--pid-file", pid_file]
    if args.server_dir:
        child_cmd.extend(["--server_dir", args.server_dir])
    if args.port is not None:
        child_cmd.extend(["--port", str(args.port)])
    if args.migrate:
        child_cmd.append("--migrate")

    popen_kwargs = {
        "stdin": subprocess.DEVNULL,
        "stderr": subprocess.STDOUT,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = (
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "DETACHED_PROCESS", 0)
        )
    else:
        popen_kwargs["start_new_session"] = True
        popen_kwargs["close_fds"] = True

    with open(log_file, "a", encoding="utf-8") as log_fp:
        proc = subprocess.Popen(child_cmd, stdout=log_fp, **popen_kwargs)

    _write_pid(pid_file, proc.pid)

    # Brief startup check to catch immediate crashes (e.g. port already in use)
    deadline = time.monotonic() + 0.8
    while time.monotonic() < deadline:
        rc = proc.poll()
        if rc is not None:
            _remove_pid(pid_file, expected_pid=proc.pid)
            print(f"Failed to start conan_server_ui (exit code {rc}).", file=sys.stderr)
            tail = _tail_file(log_file)
            if tail:
                print(f"--- {log_file} ---\n{tail}", file=sys.stderr)
            return 1
        time.sleep(0.05)

    print(f"conan_server_ui started (PID {proc.pid})")
    print(f"  PID file: {pid_file}")
    print(f"  Log file: {log_file}")
    return 0


def _cmd_stop(args) -> int:
    pid_file = args.pid_file or default_pid_file(args.server_dir)
    pid = _read_pid(pid_file)
    if pid is None:
        print(f"conan_server_ui is not running (no PID file at {pid_file}).")
        return 0

    if not _is_process_running(pid):
        _remove_pid(pid_file)
        print(f"conan_server_ui is not running (cleaned up stale PID {pid}).")
        return 0

    _terminate_process(pid, force=args.force)
    deadline = time.monotonic() + max(0.5, float(args.timeout))
    while time.monotonic() < deadline:
        if not _is_process_running(pid):
            _remove_pid(pid_file)
            print(f"conan_server_ui stopped (PID {pid}).")
            return 0
        time.sleep(0.1)

    # Escalate to force kill if graceful stop timed out
    _terminate_process(pid, force=True)
    end_force = time.monotonic() + 3.0
    while time.monotonic() < end_force:
        if not _is_process_running(pid):
            _remove_pid(pid_file)
            print(f"conan_server_ui force-stopped (PID {pid}).")
            return 0
        time.sleep(0.1)

    print(f"Failed to stop conan_server_ui (PID {pid}).", file=sys.stderr)
    return 1


def _cmd_status(args) -> int:
    pid_file = args.pid_file or default_pid_file(args.server_dir)
    log_file = args.log_file or default_log_file(args.server_dir)
    pid = _read_pid(pid_file)
    if pid is not None and _is_process_running(pid):
        print(f"conan_server_ui is running (PID {pid})")
        print(f"  PID file: {pid_file}")
        print(f"  Log file: {log_file}")
        return 0
    if pid is not None:
        _remove_pid(pid_file)
        print(f"conan_server_ui is stopped (cleaned up stale PID {pid}).")
    else:
        print("conan_server_ui is stopped.")
    return 3


def _cmd_restart(args) -> int:
    stop_rc = _cmd_stop(args)
    if stop_rc != 0:
        return stop_rc
    return _cmd_start(args)


def _add_common_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--server_dir",
        "-d",
        default=None,
        help="Specify where to store server config and data (default: CONAN_SERVER_HOME or ~/.conan_server).",
    )
    parser.add_argument(
        "--pid-file",
        default=None,
        help="Custom PID file path (default: <server_dir>/conan_server_ui.pid).",
    )


def _add_run_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--migrate",
        default=False,
        action="store_true",
        help="Run the pending migrations.",
    )
    parser.add_argument(
        "--host",
        default="0.0.0.0",
        help="Bind host address (default: 0.0.0.0).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="Override port from server.conf.",
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="conan_server_ui",
        description="Launch and manage conan_server with a minimalist nginx-style directory browser UI.",
    )
    sub = parser.add_subparsers(dest="command", metavar="{start,stop,restart,status,run}")

    p_start = sub.add_parser("start", help="Start conan_server_ui in the background.")
    _add_common_args(p_start)
    _add_run_args(p_start)
    p_start.add_argument(
        "--log-file",
        default=None,
        help="Log file path (default: <server_dir>/conan_server_ui.log).",
    )
    p_start.add_argument(
        "--foreground",
        "-f",
        default=False,
        action="store_true",
        help="Run in the foreground instead of detaching.",
    )

    p_stop = sub.add_parser("stop", help="Stop the running background conan_server_ui.")
    _add_common_args(p_stop)
    p_stop.add_argument(
        "--timeout",
        type=float,
        default=10.0,
        help="Seconds to wait for graceful stop before force-killing (default: 10).",
    )
    p_stop.add_argument(
        "--force",
        default=False,
        action="store_true",
        help="Immediately force-kill the process.",
    )

    p_restart = sub.add_parser("restart", help="Restart the background conan_server_ui.")
    _add_common_args(p_restart)
    _add_run_args(p_restart)
    p_restart.add_argument(
        "--log-file",
        default=None,
        help="Log file path (default: <server_dir>/conan_server_ui.log).",
    )
    p_restart.add_argument(
        "--timeout",
        type=float,
        default=10.0,
        help="Seconds to wait for graceful stop (default: 10).",
    )
    p_restart.add_argument(
        "--force",
        default=False,
        action="store_true",
        help="Force-kill during stop.",
    )
    p_restart.set_defaults(foreground=False)

    p_status = sub.add_parser("status", help="Show whether conan_server_ui is running.")
    _add_common_args(p_status)
    p_status.add_argument("--log-file", default=None, help=argparse.SUPPRESS)

    p_run = sub.add_parser("run", help="Run conan_server_ui in the foreground (default if no subcommand).")
    _add_common_args(p_run)
    _add_run_args(p_run)

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)

    # Keep backwards compatibility: bare `conan_server_ui` or `conan_server_ui -d ...` runs foreground,
    # while `conan_server_ui -h` / `--help` displays top-level help with subcommands.
    if not raw_argv:
        raw_argv = ["run"]
    elif raw_argv[0] not in _SUBCOMMANDS and raw_argv[0] not in ("-h", "--help"):
        raw_argv = ["run"] + raw_argv

    parser = _build_parser()
    args = parser.parse_args(raw_argv)

    handlers = {
        "start": _cmd_start,
        "stop": _cmd_stop,
        "restart": _cmd_restart,
        "status": _cmd_status,
        "run": _cmd_run,
    }
    rc = handlers[args.command](args)
    if argv is None and rc != 0:
        sys.exit(rc)
    return rc


if __name__ == "__main__":
    main()
