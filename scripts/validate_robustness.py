#!/usr/bin/env python3
"""Robustness checks for vz-runner before publishing benchmarks.

Runs from the project root:
    python3 scripts/validate_robustness.py

Checks:
1. Repeated save/resume cycles (state drift, snapshot size).
2. Resume after real workload (running nginx container).
3. Stateful TCP connection behaviour after resume (best-effort).
4. Kill -9 of vz-runner does not leak an orphan VM process.
5. vsock/exec file-descriptor leaks on host and inside guest.
6. CNI cleanup after container removal.
7. Two-project isolation and host port conflict handling.
8. Restart policy across a save/resume cycle.
9. UDP port forwarding across a save/resume cycle.

Each test prints PASS/FAIL with details; final summary at the end.
"""

import os
import plistlib
import signal
import subprocess
import sys
import time
from pathlib import Path


def _free_port(start: int) -> int:
    """A host port nothing listens on (any address), from start upwards:
    fixed 8080/8081 collided with whatever the Mac already runs there."""
    import socket
    for port in range(start, start + 200):
        for host in ("0.0.0.0", "127.0.0.1"):
            with socket.socket() as s:
                try:
                    s.bind((host, port))
                except OSError:
                    break
        else:
            return port
    raise RuntimeError(f"no free host port near {start}")


PORT_A = _free_port(18080)
PORT_B = _free_port(PORT_A + 1)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
VZ_RUNNER = PROJECT_ROOT / ".build" / "release" / "vz-runner"
# ANVIL_INSTANCE=dev validates the development instance; everything below,
# the daemons it kills included, belongs to that instance only.
INSTANCE = os.environ.get("ANVIL_INSTANCE", "")
_SUFFIX = "-" + INSTANCE if INSTANCE else ""
SHARE_DIR = Path("/tmp/anvil-share" + _SUFFIX)
STATE_DIR = Path.home() / (".anvil-vz" + _SUFFIX)
SNAPSHOT_DIR = STATE_DIR / "snapshots"
SNAPSHOT_FILE = SNAPSHOT_DIR / "default.vzstate"
LOG_FILE = Path(f"/tmp/validate_robustness{_SUFFIX}.log")
# CI must exercise the resume path, not silently fall back to cold boots. A
# locked Mac cannot use the Secure Enclave key that seals the saved state,
# and the screen lock on the self-hosted workstation is outside the job's
# control: while the screen is locked the resume-dependent checks are
# recorded as SKIP instead of FAIL (the rest of the suite still runs), while
# on an unlocked Mac an unexpected cold boot still fails the run.
REQUIRE_RESUME = os.environ.get("ANVIL_REQUIRE_RESUME") == "1"

# results holds (name, ok, detail); ok is None for a skipped check.
results: list[tuple[str, bool | None, str]] = []


class ResumeUnavailable(RuntimeError):
    """The snapshot restore cannot run (a locked Mac): the check is skipped."""


def screen_locked() -> bool:
    """Whether the console session's screen is locked, read from the
    IORegistry's IOConsoleUsers (same source as the host's
    macScreenIsLocked). CGSessionCopyCurrentDictionary is not usable here:
    it reports the caller's audit session, and the CI runner's LaunchAgent
    (SessionCreate) and its children sit in their own session where the lock
    flag is missing, so a locked screen looked unlocked. False when the
    state cannot be determined."""
    if sys.platform != "darwin":
        return False
    try:
        proc = subprocess.run(["/usr/sbin/ioreg", "-n", "Root", "-d1", "-a"],
                              capture_output=True, timeout=30)
        users = plistlib.loads(proc.stdout).get("IOConsoleUsers", [])
        console = [u for u in users if u.get("kCGSSessionOnConsoleKey") is True]
        return any(bool(u.get("CGSSessionScreenIsLocked", False)) for u in (console or users))
    except Exception:
        return False


LOCKED_SKIP = ("skipped: the Mac screen is locked and a locked Mac cannot restore a "
               "snapshot (the Secure Enclave key is unusable) — unlock the Mac to "
               "exercise the resume path")


def record_skip(name: str, detail: str) -> None:
    record(name, None, detail)


def skip_if_locked(name: str) -> bool:
    """Resume-dependent tests call this first: on a locked Mac the restore
    path cannot run, so record SKIP and return, letting the rest of the
    suite continue. On an unlocked Mac the test runs and fails loudly."""
    if not screen_locked():
        return False
    record_skip(name, LOCKED_SKIP)
    return True


def log(msg: str) -> None:
    print(msg, flush=True)


def run_host(cmd: list[str], timeout: float = 30.0, check: bool = True) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout,
        cwd=PROJECT_ROOT,
    )
    if check and proc.returncode != 0:
        raise RuntimeError(f"host cmd failed {' '.join(cmd)}: {proc.stderr or proc.stdout}")
    return proc


def kill_daemon() -> None:
    # Only this instance's daemon: its command line names files in
    # STATE_DIR/. A bare "vz-runner" pattern killed the usual service too.
    subprocess.run(["pkill", "-9", "-f", f"vz-runner .*{STATE_DIR}/"], capture_output=True)
    time.sleep(0.5)
    for name in ("daemon.pid", "run.json"):
        (STATE_DIR / name).unlink(missing_ok=True)


def remove_snapshots() -> None:
    import shutil
    if SNAPSHOT_DIR.exists():
        shutil.rmtree(SNAPSHOT_DIR)


def start_daemon(fresh: bool = False, extra_args: list[str] | None = None,
                 env: dict[str, str] | None = None) -> subprocess.Popen:
    LOG_FILE.unlink(missing_ok=True)
    SHARE_DIR.mkdir(parents=True, exist_ok=True)
    # The persistent containerd disk is required for container starts: the
    # virtiofs fallback for /var/lib breaks the native snapshotter (read-only
    # rootfs errors from runc), the same reason the bench-harness drivers
    # always pass --containerd-disk.
    disk = os.environ.get("ANVIL_VALIDATE_DISK",
                          str(STATE_DIR / "validate-disk.img"))
    if not os.path.exists(disk):
        # Sparse image, the same way anvil-service.sh provisions its disk.
        os.makedirs(os.path.dirname(disk), exist_ok=True)
        subprocess.run(["/bin/dd", "if=/dev/zero", f"of={disk}", "bs=1",
                        "count=0", "seek=10g"], check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    cmd = [str(VZ_RUNNER), "daemon", "--share", str(SHARE_DIR),
           "--containerd-disk", disk, *(extra_args or [])]
    if fresh:
        remove_snapshots()
    return subprocess.Popen(
        cmd,
        stdout=open(LOG_FILE, "w"),
        stderr=subprocess.STDOUT,
        cwd=PROJECT_ROOT,
        env={**os.environ, **(env or {})},
    )


def wait_for_marker(marker: str, timeout: float = 120.0) -> float:
    t0 = time.time()
    while time.time() - t0 < timeout:
        if LOG_FILE.exists():
            text = LOG_FILE.read_text(errors="replace")
            if marker in text:
                return time.time() - t0
        time.sleep(0.1)
    raise TimeoutError(f"marker not found within {timeout}s: {marker}")


def wait_for_resume(timeout: float = 60.0) -> float:
    elapsed = wait_for_marker("daemon ready", timeout=timeout)
    log_text = LOG_FILE.read_text(errors="replace")
    if "restore failed" in log_text:
        # VZ answers a restore on a locked Mac with Code=12 permission
        # denied; classify by the console session rather than the host's log
        # note (the daemon runs in the runner's session, not the console's).
        if screen_locked():
            raise ResumeUnavailable(LOCKED_SKIP)
        if REQUIRE_RESUME:
            raise RuntimeError(
                "snapshot restore failed and the VM cold-booted instead; the "
                "suite is not exercising resume (a locked Mac cannot use the "
                "Secure Enclave key — keep the test machine unlocked)")
    return elapsed


def vz_exec(*args: str, timeout: float = 60.0) -> subprocess.CompletedProcess:
    return run_host([str(VZ_RUNNER), "exec", *args], timeout=timeout)


# Containers are driven through anvil's Docker API socket — the same endpoint
# users configure their docker context to. A containerd namespace maps to a
# Docker network here: `--network <name>` puts the container into the
# namespace/conflist of that name (see guest-agent createDockerContainer).
DOCKER_SOCKET = STATE_DIR / "docker.sock"


def docker(*args: str, network: str | None = None,
           timeout: float = 60.0) -> subprocess.CompletedProcess:
    full = ["docker", "--host", f"unix://{DOCKER_SOCKET}"]
    if network and args:
        # --network is a run/create flag: it goes after the subcommand (the
        # CLI rejects it as a global flag).
        args = (args[0], "--network", network, *args[1:])
    return run_host([*full, *args], timeout=timeout)


def vz_pull(namespace: str, image: str, attempts: int = 3) -> None:
    """Pull with retries: the VZ NAT path to registries sporadically resets
    the first TLS connection, which would otherwise fail a whole test."""
    last = None
    for i in range(attempts):
        try:
            docker("pull", image, timeout=300)
            return
        except Exception as e:  # noqa: BLE001 - retried below
            last = e
            time.sleep(2)
    raise last


def remove_all_containers() -> None:
    """Containers survive cold boots (as a Docker daemon restart keeps
    them): every test starts from none."""
    ids = run_host(["docker", "--host", f"unix://{DOCKER_SOCKET}", "ps", "-aq"],
                   timeout=120.0, check=False).stdout.split()
    if ids:
        run_host(["docker", "--host", f"unix://{DOCKER_SOCKET}", "rm", "-f", *ids],
                 timeout=120.0, check=False)


def snapshot_size() -> int:
    return SNAPSHOT_FILE.stat().st_size if SNAPSHOT_FILE.exists() else 0


def stop_daemon(proc: subprocess.Popen) -> None:
    proc.send_signal(signal.SIGTERM)
    # 120s: a graceful shutdown first syncs /var/lib/containerd to the virtiofs
    # share, which can take tens of seconds for a few hundred MB. Waiting less
    # kills the daemon mid-sync and leaves orphan sync children.
    try:
        proc.wait(timeout=120.0)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
    kill_daemon()


def record(name: str, ok: bool | None, detail: str) -> None:
    results.append((name, ok, detail))
    status = "SKIP" if ok is None else ("PASS" if ok else "FAIL")
    log(f"[{status}] {name}: {detail}")


# ---------------------------------------------------------------------------
# Test 1: repeated save/resume cycles
# ---------------------------------------------------------------------------
def test_repeated_resume_cycles() -> None:
    log("\n=== Test: repeated save/resume cycles ===")
    if skip_if_locked("repeated save/resume cycles"):
        return
    kill_daemon()
    proc = start_daemon(fresh=True)
    try:
        wait_for_marker("daemon ready")
        remove_all_containers()
        # Prepare a clean snapshot with the image cached but no container.
        if (SHARE_DIR / "nginx.tar").exists():
            docker("load", "-i", str(SHARE_DIR / "nginx.tar"), timeout=120)
        else:
            vz_pull("project-a", "nginx")

        base_size = snapshot_size()
        sizes = [base_size]
        times = []
        failures = 0
        last_failure: Exception | None = None

        for i in range(1, 11):
            # Each iteration: stop (save) -> start (resume) -> exec health check.
            stop_daemon(proc)
            sizes.append(snapshot_size())
            proc = start_daemon(fresh=False)
            try:
                times.append(wait_for_resume(timeout=60.0))
                vz_exec("uname", "-a", timeout=10.0)
            except ResumeUnavailable:
                raise  # the screen locked mid-test: skip, do not count a failure
            except Exception as e:
                failures += 1
                last_failure = e
                log(f"  cycle {i} failed: {e}")
                break

        stop_daemon(proc)
        if not times:
            # The summary below divides by len(times); without a single
            # resume it reported "division by zero" instead of the cause.
            raise RuntimeError(f"no cycle resumed (last failure: {last_failure})")
        detail = (
            f"10 cycles, {failures} failures, "
            f"resume ready avg={sum(times)/len(times):.2f}s max={max(times):.2f}s, "
            f"snapshot sizes min={min(sizes)//1024//1024}MB max={max(sizes)//1024//1024}MB"
        )
        record("repeated save/resume cycles", failures == 0, detail)
    except ResumeUnavailable as e:
        stop_daemon(proc)
        record_skip("repeated save/resume cycles", str(e))
    except Exception as e:
        stop_daemon(proc)
        record("repeated save/resume cycles", False, str(e))


# ---------------------------------------------------------------------------
# Test 2: resume after real workload
# ---------------------------------------------------------------------------
def test_resume_after_workload() -> None:
    log("\n=== Test: resume after running workload ===")
    if skip_if_locked("resume after workload"):
        return
    kill_daemon()
    proc = start_daemon(fresh=True)
    try:
        wait_for_marker("daemon ready")
        remove_all_containers()
        if (SHARE_DIR / "nginx.tar").exists():
            docker("load", "-i", str(SHARE_DIR / "nginx.tar"), timeout=120)
        docker("run", "-d", "-p", f"{PORT_A}:80", "--name", "nginx", "nginx", network="project-a")
        # Let it serve for a few seconds before saving.
        for _ in range(30):
            p = run_host(["curl", "--noproxy", "*", "-s", "-o", "/dev/null", "-w", "%{http_code}", f"http://localhost:{PORT_A}"], check=False)
            if p.stdout.strip() == "200":
                break
            time.sleep(0.2)
        else:
            raise RuntimeError("nginx did not serve 200 before suspend")

        # Stop daemon -> saves snapshot with running container.
        stop_daemon(proc)

        # Resume and check container is still reachable.
        proc = start_daemon(fresh=False)
        resume_time = wait_for_resume(timeout=60.0)
        for _ in range(30):
            p = run_host(["curl", "--noproxy", "*", "-s", "-o", "/dev/null", "-w", "%{http_code}", f"http://localhost:{PORT_A}"], check=False)
            if p.stdout.strip() == "200":
                break
            time.sleep(0.2)
        else:
            raise RuntimeError("nginx not reachable after resume")

        stop_daemon(proc)
        record("resume after workload", True, f"resume ready {resume_time:.2f}s, curl -> 200 after resume")
    except ResumeUnavailable as e:
        stop_daemon(proc)
        record_skip("resume after workload", str(e))
    except Exception as e:
        stop_daemon(proc)
        record("resume after workload", False, str(e))


# ---------------------------------------------------------------------------
# Test 3: stateful TCP connection across resume
# ---------------------------------------------------------------------------
def test_stateful_connection() -> None:
    log("\n=== Test: stateful TCP connection across resume ===")
    if skip_if_locked("stateful TCP across resume"):
        return
    kill_daemon()
    proc = start_daemon(fresh=True)
    try:
        wait_for_marker("daemon ready")
        remove_all_containers()
        if (SHARE_DIR / "nginx.tar").exists():
            docker("load", "-i", str(SHARE_DIR / "nginx.tar"), timeout=120)
        docker("run", "-d", "-p", f"{PORT_A}:80", "--name", "nginx", "nginx", network="project-a")
        for _ in range(30):
            p = run_host(["curl", "--noproxy", "*", "-s", "-o", "/dev/null", "-w", "%{http_code}", f"http://localhost:{PORT_A}"], check=False)
            if p.stdout.strip() == "200":
                break
            time.sleep(0.2)
        else:
            raise RuntimeError("nginx not reachable")

        # Open a keep-alive HTTP connection from the host.
        import socket
        sock = socket.create_connection(("localhost", PORT_A), timeout=5.0)
        sock.sendall(b"GET / HTTP/1.1\r\nHost: localhost\r\nConnection: keep-alive\r\n\r\n")
        # Read first response.
        sock.settimeout(2.0)
        try:
            data = sock.recv(4096)
        except socket.timeout:
            data = b""
        if b"200 OK" not in data:
            raise RuntimeError("initial keep-alive request did not return 200")

        # Suspend/resume.
        stop_daemon(proc)
        proc = start_daemon(fresh=False)
        wait_for_resume(timeout=60.0)

        # Try to reuse the same socket.
        try:
            sock.settimeout(5.0)
            sock.sendall(b"GET / HTTP/1.1\r\nHost: localhost\r\nConnection: keep-alive\r\n\r\n")
            data2 = sock.recv(4096)
            reused = b"200 OK" in data2
            detail = "same socket reused and got 200" if reused else "same socket failed after resume (expected)"
        except Exception as e:
            reused = False
            detail = f"same socket failed after resume: {e}"
        finally:
            sock.close()

        stop_daemon(proc)
        # We do not require reuse to succeed; stateful connections across VM
        # suspend are allowed to break. We only record what happened.
        record("stateful TCP across resume", True, detail)
    except ResumeUnavailable as e:
        stop_daemon(proc)
        record_skip("stateful TCP across resume", str(e))
    except Exception as e:
        stop_daemon(proc)
        record("stateful TCP across resume", False, str(e))


# ---------------------------------------------------------------------------
# Test 4: kill -9 cleanup
# ---------------------------------------------------------------------------
def test_kill9_cleanup() -> None:
    log("\n=== Test: kill -9 of vz-runner ===")
    kill_daemon()
    proc = start_daemon(fresh=True)
    try:
        wait_for_marker("daemon ready")
        remove_all_containers()
        pid = proc.pid
        os.kill(pid, signal.SIGKILL)
        proc.wait()
        time.sleep(5.0)
        # A shared Virtualization.framework XPC service may stay alive on macOS;
        # what matters is that vz-runner itself is gone and the singleton lock
        # is released so a new daemon can start immediately.
        ps = run_host(["ps", "aux"], check=False)
        # This instance's processes only: they name files in STATE_DIR/.
        remaining = [line for line in ps.stdout.splitlines()
                     if "vz-runner" in line and f"{STATE_DIR}/" in line and "validate_robustness" not in line]
        if remaining:
            record("kill -9 cleanup", False, f"orphan vz-runner processes: {len(remaining)}")
            return

        # Verify the lock file is gone and a fresh daemon can start.
        (STATE_DIR / "daemon.pid").unlink(missing_ok=True)
        proc2 = start_daemon(fresh=True)
        try:
            wait_for_marker("daemon ready", timeout=60.0)
            stop_daemon(proc2)
            record("kill -9 cleanup", True, "vz-runner gone, lock released, fresh daemon starts after kill -9")
        except Exception as e:
            stop_daemon(proc2)
            record("kill -9 cleanup", False, f"fresh daemon failed to start after kill -9: {e}")
    except Exception as e:
        kill_daemon()
        record("kill -9 cleanup", False, str(e))


# ---------------------------------------------------------------------------
# Test 5: FD leaks after many execs
# ---------------------------------------------------------------------------
def _count_host_fds(pid: int) -> int:
    try:
        out = subprocess.run(["lsof", "-p", str(pid)], capture_output=True, text=True, timeout=5).stdout
        return max(0, len(out.splitlines()) - 1)
    except Exception:
        return -1


def _guest_agent_fd_count() -> int:
    # No awk/cut/wc in the minimal initramfs; parse ps output with the shell
    # and count fds by iterating over /proc/$pid/fd/*.
    script = (
        'set -- $(ps -o pid,comm | grep guest-agent); pid=$1; '
        'count=0; for f in /proc/$pid/fd/*; do count=$((count+1)); done; echo $count'
    )
    try:
        out = vz_exec("sh", "-c", script, timeout=10.0).stdout.strip()
        return int(out.splitlines()[-1]) if out.splitlines() else -1
    except Exception:
        return -1


def test_fd_leaks() -> None:
    log("\n=== Test: exec FD leaks ===")
    kill_daemon()
    proc = start_daemon(fresh=True)
    try:
        wait_for_marker("daemon ready")
        remove_all_containers()
        host_before = _count_host_fds(proc.pid)
        guest_before = _guest_agent_fd_count()
        for i in range(50):
            vz_exec("echo", "ok", timeout=10.0)
        host_after = _count_host_fds(proc.pid)
        guest_after = _guest_agent_fd_count()
        stop_daemon(proc)
        detail = (
            f"host fds {host_before} -> {host_after}, "
            f"guest-agent fds {guest_before} -> {guest_after}"
        )
        # Allow a small delta for logs/sockets; fail only on clear growth.
        host_ok = host_before == -1 or host_after == -1 or host_after <= host_before + 5
        guest_ok = guest_before == -1 or guest_after == -1 or guest_after <= guest_before + 5
        record("exec FD leaks", host_ok and guest_ok, detail)
    except Exception as e:
        stop_daemon(proc)
        record("exec FD leaks", False, str(e))


# ---------------------------------------------------------------------------
# Test 6: CNI cleanup
# ---------------------------------------------------------------------------
def _iptables_nat_rules() -> int:
    try:
        out = vz_exec("iptables", "-t", "nat", "-S", timeout=10.0).stdout
        return len([l for l in out.splitlines() if l.startswith("-A")])
    except Exception:
        return -1


def _bridge_interfaces() -> list[str]:
    try:
        out = vz_exec("ip", "link", "show", "type", "bridge", timeout=10.0).stdout
        return [line.split(":")[1].strip() for line in out.splitlines() if ": br-" in line or ": " in line and "br-" in line]
    except Exception:
        return []


def test_cni_cleanup() -> None:
    log("\n=== Test: CNI cleanup after compose down ===")
    kill_daemon()
    proc = start_daemon(fresh=True)
    try:
        wait_for_marker("daemon ready")
        remove_all_containers()
        if (SHARE_DIR / "nginx.tar").exists():
            docker("load", "-i", str(SHARE_DIR / "nginx.tar"), timeout=120)
        docker("run", "-d", "-p", f"{PORT_A}:80", "--name", "nginx", "nginx", network="project-a")
        rules_with_container = _iptables_nat_rules()
        bridges_with_container = _bridge_interfaces()
        docker("rm", "-f", "nginx", timeout=30.0)
        rules_after = _iptables_nat_rules()
        bridges_after = _bridge_interfaces()
        stop_daemon(proc)
        ok = rules_after <= rules_with_container and len(bridges_after) <= len(bridges_with_container)
        detail = (
            f"iptables NAT app-rules: {rules_with_container} -> {rules_after}, "
            f"bridges: {bridges_with_container} -> {bridges_after}"
        )
        record("CNI cleanup", ok, detail)
    except Exception as e:
        stop_daemon(proc)
        record("CNI cleanup", False, str(e))


# ---------------------------------------------------------------------------
# Test 7: two-project isolation and port conflict
# ---------------------------------------------------------------------------
def test_two_projects() -> None:
    log("\n=== Test: two-project isolation and port conflict ===")
    kill_daemon()
    proc = start_daemon(fresh=True)
    try:
        wait_for_marker("daemon ready")
        remove_all_containers()
        if (SHARE_DIR / "nginx.tar").exists():
            docker("load", "-i", str(SHARE_DIR / "nginx.tar"), timeout=120)
            docker("load", "-i", str(SHARE_DIR / "nginx.tar"), timeout=120)
        docker("run", "-d", "-p", f"{PORT_A}:80", "--name", "nginx-a", "nginx", network="project-a")
        docker("run", "-d", "-p", f"{PORT_B}:80", "--name", "nginx-b", "nginx", network="project-b")

        def wait_http(url: str) -> str:
            for _ in range(50):
                p = run_host(["curl", "--noproxy", "*", "-s", "-o", "/dev/null", "-w", "%{http_code}", url], check=False)
                if p.stdout.strip() == "200":
                    return "200"
                time.sleep(0.2)
            return "000"

        a_code = wait_http(f"http://localhost:{PORT_A}")
        b_code = wait_http(f"http://localhost:{PORT_B}")
        both_reachable = a_code == "200" and b_code == "200"

        # Try to bind the same host port in project-b. With the host-port
        # conflict check in guest-agent this must fail before the container is
        # created, with a clear error message.
        conflict = run_host(
            ["docker", "--host", f"unix://{DOCKER_SOCKET}", "run", "--network", "project-b",
             "-d", "-p", f"{PORT_A}:80", "--name", "nginx-b-conflict", "nginx"],
            timeout=30.0,
            check=False,
        )
        conflict_rejected = conflict.returncode != 0
        if not conflict_rejected:
            docker("rm", "-f", "nginx-b-conflict", timeout=30.0)

        # After the rejected conflict attempt, project-a's port must still work.
        a_after = wait_http(f"http://localhost:{PORT_A}")

        docker("rm", "-f", "nginx-a", timeout=30.0)
        docker("rm", "-f", "nginx-b", timeout=30.0)
        stop_daemon(proc)

        ok = both_reachable and conflict_rejected and a_after == "200"
        detail = (
            f"project-a:{PORT_A}={a_code} project-b:{PORT_B}={b_code}, "
            f"duplicate host port rejected={conflict_rejected}, "
            f"project-a:{PORT_A} after conflict attempt={a_after}"
        )
        record("two-project isolation", ok, detail)
    except Exception as e:
        stop_daemon(proc)
        record("two-project isolation", False, str(e))


# ---------------------------------------------------------------------------
# Test 8: restart policy survives a save/resume cycle
# ---------------------------------------------------------------------------
def test_restart_policy_survives_resume() -> None:
    log("\n=== Test: restart policy across save/resume ===")
    if skip_if_locked("restart policy across save/resume"):
        return
    kill_daemon()
    proc = start_daemon(fresh=True)
    try:
        wait_for_marker("daemon ready")
        remove_all_containers()
        vz_pull("project-a", "alpine")
        # The container fails once (marker missing), then sleeps: the
        # restart monitor in guest-agent must bring it back up.
        docker("run", "-d", "--restart", "on-failure:3",
                "--name", "restarting", "alpine", "sh", "-c",
                "[ -f /tmp/m ] && sleep 300 || { touch /tmp/m; exit 1; }",
                network="project-a")

        def wait_running(timeout: float = 40.0) -> bool:
            deadline = time.time() + timeout
            while time.time() < deadline:
                st = run_host(["docker", "--host", f"unix://{DOCKER_SOCKET}",
                               "inspect", "--format", "{{.State.Status}}", "restarting"],
                              timeout=30.0, check=False)
                if st.stdout.strip() == "running":
                    return True
                time.sleep(1.0)
            return False

        if not wait_running():
            raise RuntimeError("container not restarted before save")
        stop_daemon(proc)  # save
        proc = start_daemon(fresh=False)  # resume
        wait_for_resume(timeout=60.0)

        # The policy registry is in guest-agent memory, which IS the
        # snapshot: after resume the monitor must still own the policy.
        # Make the workload fail on its own (killing its sleep sends the
        # `||` branch: exit 1) and expect a restart. Not `docker kill`: as
        # in Docker, a user kill disables the policy (ExitOnNext).
        docker("exec", "restarting", "pkill", "sleep", timeout=30.0)
        time.sleep(2.0)
        restarted = wait_running()
        # A user stop must still win after the resume.
        docker("stop", "-t", "1", "restarting", timeout=60.0)
        time.sleep(4.0)
        st = run_host(["docker", "--host", f"unix://{DOCKER_SOCKET}",
                       "inspect", "--format", "{{.State.Status}}", "restarting"],
                      timeout=30.0, check=False)
        stop_daemon(proc)
        ok = restarted and st.stdout.strip() == "exited"
        record("restart policy across save/resume", ok,
               f"restarted after resume+kill={restarted}, stopped state={st.stdout.strip()!r}")
    except ResumeUnavailable as e:
        stop_daemon(proc)
        record_skip("restart policy across save/resume", str(e))
    except Exception as e:
        stop_daemon(proc)
        record("restart policy across save/resume", False, str(e))


# ---------------------------------------------------------------------------
# Test 9: UDP port forwarding survives a save/resume cycle
# ---------------------------------------------------------------------------
def test_udp_survives_resume() -> None:
    log("\n=== Test: UDP forwarding across save/resume ===")
    if skip_if_locked("UDP forwarding across save/resume"):
        return
    kill_daemon()
    proc = start_daemon(fresh=True)
    try:
        wait_for_marker("daemon ready")
        remove_all_containers()
        vz_pull("project-a", "alpine")
        docker("run", "-d", "-p", "25361:15361/udp",
                "--name", "udpecho", "alpine", "sh", "-c",
                # busybox nc -l -u serves only its first sender until it
                # exits; the host relays each client (and every daemon
                # instance) from a new source port, so recycle it.
                "while true; do echo -n UDP-UP | timeout 3 nc -l -u -p 15361; done",
                network="project-a")
        time.sleep(2.0)

        def udp_probe() -> str:
            p = run_host(["sh", "-c", "echo ping | nc -u -w 3 localhost 25361"],
                         timeout=10.0, check=False)
            return p.stdout.strip()

        before = udp_probe()
        stop_daemon(proc)  # save
        proc = start_daemon(fresh=False)  # resume
        wait_for_resume(timeout=60.0)
        time.sleep(4.0)  # scanner push + listener rebind + a fresh nc
        after = udp_probe()

        docker("rm", "-f", "udpecho", timeout=30.0)
        stop_daemon(proc)
        ok = before == "UDP-UP" and after == "UDP-UP"
        record("UDP forwarding across save/resume", ok,
               f"before={before!r} after_resume={after!r}")
    except ResumeUnavailable as e:
        stop_daemon(proc)
        record_skip("UDP forwarding across save/resume", str(e))
    except Exception as e:
        stop_daemon(proc)
        record("UDP forwarding across save/resume", False, str(e))


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# Containers survive a cold boot; restart policies apply at boot
# ---------------------------------------------------------------------------
def test_containers_survive_cold_boot() -> None:
    log("\n=== Test: containers across a cold boot ===")
    kill_daemon()
    proc = start_daemon(fresh=True)
    try:
        wait_for_marker("daemon ready")
        remove_all_containers()
        vz_pull("default", "alpine")
        docker("run", "-d", "--restart", "always", "--name", "cb-always", "alpine", "sleep", "300")
        docker("run", "-d", "--restart", "unless-stopped", "--name", "cb-unless", "alpine", "sleep", "300")
        docker("stop", "-t", "1", "cb-unless")
        run_host(["docker", "--host", f"unix://{DOCKER_SOCKET}", "run", "--name", "cb-exit3",
                  "alpine", "sh", "-c", "exit 3"], check=False, timeout=60.0)
        docker("run", "-d", "--rm", "--name", "cb-rm", "alpine", "sleep", "300")
        stop_daemon(proc)
        proc = start_daemon(fresh=True)  # cold boot: no snapshot
        wait_for_marker("daemon ready")
        deadline = time.time() + 30
        states: dict[str, str] = {}
        while time.time() < deadline:
            out = docker("ps", "-a", "--format", "{{.Names}} {{.State}} {{.Status}}").stdout
            states = {l.split()[0]: l for l in out.splitlines() if l.strip()}
            if "cb-always" in states and " running " in states["cb-always"]:
                break
            time.sleep(1)
        stop_daemon(proc)
        problems = []
        if " running " not in states.get("cb-always", ""):
            problems.append(f"always not restarted: {states.get('cb-always')}")
        if " exited " not in states.get("cb-unless", ""):
            problems.append(f"user-stopped unless-stopped restarted: {states.get('cb-unless')}")
        if "Exited (3)" not in states.get("cb-exit3", ""):
            problems.append(f"exit code lost: {states.get('cb-exit3')}")
        if "cb-rm" in states:
            problems.append("--rm container kept")
        record("containers across cold boot", not problems, "; ".join(problems) or
               "always restarted, unless-stopped kept stopped, exit code kept, --rm removed")
    except Exception as e:
        stop_daemon(proc)
        record("containers across cold boot", False, str(e))


def test_idle_memory_release() -> None:
    log("\n=== Test: idle memory release ===")
    if skip_if_locked("idle memory release"):
        return
    kill_daemon()
    proc = start_daemon(fresh=True, extra_args=["--idle", "3"], env={"ANVIL_IDLE_RELEASE": "3"})
    try:
        wait_for_marker("daemon ready")
        remove_all_containers()
        vz_pull("default", "alpine")
        wait_for_marker("idle VM stopped to free its memory", timeout=60.0)
        t0 = time.time()
        out = docker("run", "--rm", "alpine", "echo", "woke").stdout.strip()
        took = time.time() - t0
        log_text = LOG_FILE.read_text(errors="replace") if LOG_FILE.exists() else ""
        if "restore failed" in log_text:
            # The wake after the idle release is a snapshot restore too.
            if screen_locked():
                raise ResumeUnavailable(LOCKED_SKIP)
            if REQUIRE_RESUME:
                raise RuntimeError(
                    "wake after the idle memory release cold-booted instead of "
                    "restoring the snapshot; the suite is not exercising resume")
        stop_daemon(proc)
        if out != "woke":
            raise RuntimeError(f"run after release: {out!r}")
        record("idle memory release", True, f"VM stopped while idle, restored for docker run in {took:.2f}s")
    except ResumeUnavailable as e:
        stop_daemon(proc)
        record_skip("idle memory release", str(e))
    except Exception as e:
        stop_daemon(proc)
        record("idle memory release", False, str(e))


def main() -> int:
    if not VZ_RUNNER.exists():
        log(f"binary not found: {VZ_RUNNER}; run 'make sign' first")
        return 1
    if screen_locked():
        log("note: the Mac screen is locked — a locked Mac cannot restore a "
            "snapshot; resume-dependent checks will be recorded as SKIP")

    test_repeated_resume_cycles()
    test_resume_after_workload()
    test_stateful_connection()
    test_kill9_cleanup()
    test_fd_leaks()
    test_cni_cleanup()
    test_two_projects()
    test_restart_policy_survives_resume()
    test_udp_survives_resume()
    test_containers_survive_cold_boot()
    test_idle_memory_release()

    log("\n=== Summary ===")
    passed = sum(1 for _, ok, _ in results if ok is True)
    skipped = sum(1 for _, ok, _ in results if ok is None)
    failed = sum(1 for _, ok, _ in results if ok is False)
    total = len(results)
    for name, ok, detail in results:
        status = "SKIP" if ok is None else ("PASS" if ok else "FAIL")
        log(f"  [{status}] {name}: {detail}")
    summary = f"{passed}/{total} checks passed"
    if skipped:
        summary += f", {skipped} skipped"
    if failed:
        summary += f", {failed} failed"
    log(f"\n{summary}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
