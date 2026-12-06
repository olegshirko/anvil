// guest-agent runs inside the Linux VM and accepts control commands over
// virtio-vsock. It is intentionally small and static-linked.
package main

import (
	"bufio"
	"bytes"
	"context"
	"encoding/binary"
	"encoding/json"
	"fmt"
	"io"
	"log"
	"net"
	"os"
	"os/exec"
	"os/signal"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"

	"github.com/containerd/containerd/v2/pkg/namespaces"
	"github.com/mdlayher/vsock"
)

// Request and Response use a simple length-prefixed JSON protocol.
type Request struct {
	Cmd  string   `json:"cmd"`
	Args []string `json:"args,omitempty"`
}

type Response struct {
	Stdout   string `json:"stdout,omitempty"`
	Stderr   string `json:"stderr,omitempty"`
	ExitCode int    `json:"exit_code"`
	Error    string `json:"error,omitempty"`
	Status   string `json:"status,omitempty"`
	// GuestIP is the current DHCP lease address, on `status` only. The host
	// daemon uses it to check the Mac's ARP entry for that address against
	// this VM's MAC: two instances that were handed the same address show up
	// as a foreign MAC there (guests cannot see each other across the VZ NAT).
	GuestIP string `json:"guestIP,omitempty"`
}

// PortMapping describes a single exposed container port.
type PortMapping struct {
	Namespace     string `json:"namespace"`
	ContainerID   string `json:"container_id"`
	Name          string `json:"name,omitempty"`
	HostPort      int    `json:"host_port"`
	ContainerPort int    `json:"container_port"`
	Protocol      string `json:"protocol,omitempty"`
	GuestIP       string `json:"guest_ip"`
	ContainerIP   string `json:"container_ip,omitempty"`
	// HostIP is the host address to bind (`-p 127.0.0.1:8080:80`); empty
	// means every interface.
	HostIP string `json:"host_ip,omitempty"`
}

// PortMapState is the full snapshot pushed to vz-runner.
type PortMapState struct {
	Mappings []PortMapping `json:"mappings"`
	// RunningContainers is the number of running tasks across namespaces;
	// the host does not idle-pause the VM while it is non-zero.
	RunningContainers int `json:"running_containers"`
	// WatchPaths are the Mac directories running containers bind-mount;
	// the host forwards file changes under them (fsevents.go).
	WatchPaths []string `json:"watch_paths,omitempty"`
	// Domains name the running containers for the host's
	// <name>.anvil.localhost proxy (domains.go).
	Domains []DomainEntry `json:"domains,omitempty"`
	// GuestIP is the VM's eth0 address (the port proxy's), also when no
	// mapping carries it.
	GuestIP string `json:"guest_ip,omitempty"`
}

func main() {
	log.SetPrefix("[guest-agent] ")
	// Microseconds: request-level latency is invisible at 1 s resolution.
	log.SetFlags(log.LstdFlags | log.Lmicroseconds)
	setupDebugLogRotation()

	// Hidden logging subcommand: the containerd shim spawns us as the
	// binary-v2 task logger (fd3/fd4 = stdout/stderr, fd5 = ready pipe).
	// Invoked as: guest-agent --log-json <path> [--max-size N --max-file M
	// --eof-marker 1], the pairs in any order.
	if path, rot, fifos, marker, ok := loggerArgsFifos(os.Args[1:]); ok {
		run := func() error { return runJSONLogger(path, rot, marker) }
		if fifos.stdout != "" {
			run = func() error { return runFifoJSONLogger(path, rot, fifos, marker) }
		}
		if err := run(); err != nil {
			log.Fatalf("log-json: %v", err)
		}
		return
	}

	ensureVMHostname()

	if len(os.Args) > 1 && os.Args[1] == "cni-gen" {
		ns := "default"
		if len(os.Args) > 2 {
			ns = os.Args[2]
		}
		if err := generateCNIConfig(ns); err != nil {
			log.Fatalf("cni-gen: %v", err)
		}
		return
	}

	// seed-entropy <file>: credit the kernel entropy pool with a host-provided
	// seed via RNDADDENTROPY. The virt kernel lacks RANDOM_TRUST_CPU and VZ
	// has no virtio-rng, so crng init otherwise takes ~10 s on boot.
	if len(os.Args) > 2 && os.Args[1] == "seed-entropy" {
		if err := seedEntropy(os.Args[2]); err != nil {
			log.Fatalf("seed-entropy: %v", err)
		}
		return
	}

	// has-ext4 <device>: exit 0 when the device carries an ext4 superblock,
	// 1 when it does not, 2 when it cannot be read. stage2 formats the
	// containerd disk only on 1 — never a disk that merely failed to mount.
	if len(os.Args) > 2 && os.Args[1] == "has-ext4" {
		os.Exit(hasExt4Exit(os.Args[2]))
	}

	log.Printf("listening on vsock port %d", listenPort)
	bootMark("agent_main")

	// guest-agent is PID 1 inside the VM. Orphaned children reparent to PID 1,
	// and containerd/runc may create short-lived hook/helper processes. Reap
	// them so they do not accumulate as zombies and deadlock containerd-shim.
	// Before anything that may call pc.get (boot finalize, the scanner):
	// assigning it inside a goroutine raced those readers.
	pc = newPersistentClient(containerdSocket)

	goLoop("reaper", reapZombies)
	// Listeners restart after a panic (each closes its socket on the way
	// out); a dead one would leave status/health saying OK.
	goLoop("port-proxy", servePortProxy)
	routeDefaultTransportThroughEgress()
	goLoop("egress-proxy", serveEgressProxy)
	goSafe("ssh-agent", serveSSHAgentForward)
	goLoop("restart-monitor", runRestartMonitor)
	goLoop("containerd-supervisor", superviseContainerd)

	// Recreate CNI conflists from the host share after a cold boot, and set
	// the clock from the host time file. Both are file I/O + a date exec on
	// the pre-listen critical path (~30-60 ms); nothing needs them before
	// the first container, and subscribe_ports re-syncs the clock anyway.
	goSafe("restore-networks", func() {
		restoreNetworkConfigs()
		bootMark("networks_restored")
		syncClockFromShare()
		bootMark("clock_synced")
	})

	// Stale anvil metadata is pruned once, in runBootFinalize, before the
	// Docker API opens. A second, timed prune here ran after it was open and
	// could delete the metadata of a container mid-create (written before
	// its containerd record exists).

	// Boot tail moved out of stage2: wait for the containerd socket, run the
	// stale-container cleanup and wait for the DHCP lease — after the control
	// channel is up. The Docker API server and exec'd commands wait on
	// bootFinalized (bounded) so container/pull operations never race a boot
	// still in flight; the status/health path does not wait.
	goSafe("boot-finalize", runBootFinalize)

	// VZ does not guarantee a sane RTC and snapshot resume leaves the clock
	// frozen at pause time; periodic sync keeps it stepping after the
	// initial set done above.
	goLoop("clock-sync", periodicClockSync)

	// Discard unused blocks on the containerd ext4 once a day so the sparse
	// disk image on the host can return space after image prune.
	goLoop("fstrim", periodicFstrim)

	scanner := newPortScanner()
	activeScanner = scanner
	goLoop("port-scanner", scanner.run)

	// Docker API server on a separate vsock port so the existing control
	// channel stays untouched.
	loadEventLog()
	bootMark("event_log")
	goLoop("event-recorder", startEventRecorder)
	goLoop("docker-api", func() { runDockerAPIServer(bootFinalized) })

	// Buildkit bridge for the buildx remote driver (lazy buildkitd start).
	goLoop("buildkit-bridge", serveBuildkitBridge)

	l, err := vsock.Listen(listenPort, nil)
	if err != nil {
		log.Fatalf("listen: %v", err)
	}
	bootMark("agent_listen")
	defer l.Close()

	// Virtio-blk queue tuning: after the listener (the host's readiness
	// probe) and the first connect have had time to land, but well before
	// the Docker API opens for the first container.
	goSafe("disk-tune", func() {
		time.Sleep(500 * time.Millisecond)
		tuneBlockDevices()
	})

	for {
		conn, err := l.Accept()
		if err != nil {
			log.Printf("accept error: %v", err)
			time.Sleep(100 * time.Millisecond) // no spin on fd exhaustion
			continue
		}
		goSafe("control-conn", func() { handle(conn, scanner) })
	}
}

func handle(conn net.Conn, scanner *portScanner) {
	defer conn.Close()

	for {
		req, err := readRequest(conn)
		if err != nil {
			if err != io.EOF {
				log.Printf("read request: %v", err)
			}
			return
		}

		if req.Cmd == "subscribe_ports" {
			handleSubscribe(conn, scanner)
			return
		}
		if req.Cmd == "fs_events" {
			handleFSEvents(conn)
			return
		}

		// Commands that touch containerd or the network wait (bounded) for
		// boot finalize — containerd up, stale cleanup done, DHCP lease in.
		// health/status stay unblocked so the host readiness gate reflects
		// agent liveness, not boot completion.
		if req.Cmd != "health" && req.Cmd != "status" {
			select {
			case <-bootFinalized:
			case <-time.After(10 * time.Second):
			}
		}

		resp := dispatch(req)
		if err := writeResponse(conn, resp); err != nil {
			log.Printf("write response: %v", err)
			return
		}
	}
}

func handleSubscribe(conn net.Conn, scanner *portScanner) {
	ch := scanner.subscribe()
	defer scanner.unsubscribe(ch)

	// A fresh subscribe means the host daemon (re)started; if this VM was
	// restored from a snapshot, the clock is stale — sync it again.
	syncClockFromShare()

	// Send full state immediately on connect (covers cold start and resume).
	if err := writePortState(conn, scanner.currentState()); err != nil {
		log.Printf("write initial port state: %v", err)
		return
	}

	for state := range ch {
		if err := writePortState(conn, state); err != nil {
			log.Printf("write port state: %v", err)
			return
		}
	}
}

// syncClockFromShare sets the VM clock from the epoch file vz-runner writes
// into the virtiofs share at VM start. VZ does not guarantee a sane RTC
// (boots can start at 1970-01-01) and after a snapshot resume the clock is
// frozen at pause time; TLS to registries fails in both cases.
func syncClockFromShare() {
	data, err := os.ReadFile("/mnt/anvil/.anvil-host-time")
	if err != nil {
		return
	}
	epoch := strings.TrimSpace(string(data))
	if epoch == "" {
		return
	}
	if out, err := exec.Command("date", "-s", "@"+epoch).CombinedOutput(); err != nil {
		log.Printf("[clock] sync from host time failed: %v: %s", err, out)
		return
	}
	log.Printf("[clock] synced from host time file (%s)", epoch)
}

// periodicClockSync keeps the guest clock within ~1 s of the host: the VZ
// RTC ticks unreliably and every idle-pause adds the paused interval as
// drift. vz-runner refreshes the time file every 5 s while the VM runs;
// we poll it and step the clock when the drift grows beyond the threshold.
// Drifted timestamps break `docker events --until` (computed host-side) and
// log timestamps.
//
// Only forward steps are applied: a backward step mid-connection breaks
// TCP timers (seen as TLS handshakes to auth.docker.io timing out inside
// buildkitd), and in practice the guest clock only ever runs behind (slow
// RTC + frozen during pauses). When the guest is momentarily ahead (poll
// racing the file refresh), no correction is needed — it falls behind on
// its own within seconds.
func periodicClockSync() {
	const hostTimeFile = "/mnt/anvil/.anvil-host-time"
	const minDrift = time.Second
	corrected := 0
	for {
		time.Sleep(5 * time.Second)
		data, err := os.ReadFile(hostTimeFile)
		if err != nil {
			continue
		}
		epoch, err := strconv.ParseInt(strings.TrimSpace(string(data)), 10, 64)
		if err != nil {
			continue
		}
		hostTime := time.Unix(epoch, 0)
		// How far the host time (per the file) is AHEAD of the guest clock.
		ahead := time.Until(hostTime)
		if ahead <= minDrift {
			continue
		}
		if out, err := exec.Command("date", "-s", "@"+strconv.FormatInt(epoch, 10)).CombinedOutput(); err != nil {
			log.Printf("[clock] periodic sync failed: %v: %s", err, out)
			continue
		}
		corrected++
		if corrected <= 3 || corrected%20 == 0 {
			log.Printf("[clock] stepped clock forward to host time (was %s behind, correction #%d)", ahead, corrected)
		}
	}
}

func dispatch(req *Request) Response {
	switch req.Cmd {
	case "health":
		// The wake path: no file reads, the daemon polls it often.
		return Response{Status: "ok"}
	case "status":
		// The lease goes on `status` only; see Response.GuestIP.
		return Response{Status: "ok", GuestIP: currentGuestIP()}
	case "exec":
		return runExec(req.Args)
	case "egress":
		return egressStatus()
	case "net_reset":
		// The host's NAT recovery asks for this when a NAT reattach did not
		// restore the guest's layer-2 path (see netreset.go).
		return resetGuestNetwork()
	case "df":
		return diskUsage("/var/lib")
	default:
		return Response{Error: fmt.Sprintf("unknown command: %s", req.Cmd), ExitCode: 1}
	}
}

func runExec(args []string) Response {
	if len(args) == 0 {
		return Response{Error: "no command", ExitCode: 1}
	}

	cmd := exec.Command(args[0], args[1:]...)
	cmd.Env = append(os.Environ(), "PATH=/bin:/sbin:/usr/bin:/usr/sbin")
	stdout, err := cmd.StdoutPipe()
	if err != nil {
		return Response{Error: err.Error(), ExitCode: 1}
	}
	stderr, err := cmd.StderrPipe()
	if err != nil {
		return Response{Error: err.Error(), ExitCode: 1}
	}
	if err := cmd.Start(); err != nil {
		return Response{Error: err.Error(), ExitCode: 1}
	}

	// Drain stdout and stderr concurrently: sequential reads deadlock as soon
	// as the child writes more than a pipe buffer (64 KiB) to stderr while
	// stdout stays open (e.g. docker compose progress output).
	var outBuf, errBuf bytes.Buffer
	var wg sync.WaitGroup
	wg.Add(2)
	go func() {
		defer wg.Done()
		_, _ = io.Copy(&outBuf, stdout)
	}()
	go func() {
		defer wg.Done()
		_, _ = io.Copy(&errBuf, stderr)
	}()
	wg.Wait()
	exitCode := 0
	if err := cmd.Wait(); err != nil {
		if exitErr, ok := err.(*exec.ExitError); ok {
			exitCode = exitErr.ExitCode()
		} else {
			exitCode = 1
		}
	}

	return Response{
		Stdout:   outBuf.String(),
		Stderr:   errBuf.String(),
		ExitCode: exitCode,
	}
}

// findHostPortConflict checks whether any requested host port is already used
// by a running container in any namespace. It returns the first conflict found.
// The container excludeID is skipped: it is the one being started.
func findHostPortConflict(ctx context.Context, ports []int, excludeID string) (*PortMapping, error) {
	cl, err := pc.get(ctx)
	if err != nil {
		return nil, err
	}
	nss, err := cl.NamespaceService().List(ctx)
	if err != nil {
		return nil, err
	}

	requested := make(map[int]struct{})
	for _, p := range ports {
		requested[p] = struct{}{}
	}

	for _, ns := range nss {
		nsCtx := namespaces.WithNamespace(ctx, ns)
		containers, err := cl.Containers(nsCtx)
		if err != nil {
			continue
		}
		for _, c := range containers {
			if excludeID != "" && c.ID() == excludeID {
				continue
			}
			labels, err := c.Labels(nsCtx)
			if err != nil {
				continue
			}
			// A stage-5 direct container runs without a containerd task, so
			// the task alone cannot say whether it holds published ports;
			// currentTaskStatus asks the supervisor record first. Missing this
			// let a second `docker run -p` reuse a port a direct container had
			// already published (the host-side check ignores anvil's own
			// listeners by design, so nothing else caught it).
			if status, known := currentTaskStatus(ctx, ns, c.ID()); !known || status != "running" {
				continue
			}
			portsJSON := portsLabel(c, nsCtx)
			if portsJSON == "" {
				continue
			}
			var mapped []cniPortMapping
			if err := json.Unmarshal([]byte(portsJSON), &mapped); err != nil {
				continue
			}
			for _, m := range mapped {
				if _, ok := requested[m.HostPort]; ok {
					return &PortMapping{
						Namespace:   ns,
						ContainerID: c.ID(),
						Name:        labels[labelName],
						HostPort:    m.HostPort,
					}, nil
				}
			}
		}
	}
	return nil, nil
}

func periodicFstrim() {
	ticker := time.NewTicker(24 * time.Hour)
	defer ticker.Stop()
	for range ticker.C {
		runDiskTrim()
	}
}

// reapZombies runs for the lifetime of the process and reaps orphaned
// grandchildren that get reparented to PID 1. Direct children spawned via
// os/exec are reaped by their own Wait(); to avoid racing it (a stolen
// zombie makes Wait fail with "waitid: no child processes"), a zombie is
// reaped only after it stays unclaimed for a grace period.
func reapZombies() {
	sigCh := make(chan os.Signal, 1)
	signal.Notify(sigCh, syscall.SIGCHLD)

	// Drain any orphans that already exist at startup.
	reapOrphans()

	for range sigCh {
		reapOrphans()
	}
}

// zombiePids lists current zombie children via /proc (state 'Z', ppid = us)
// without reaping them.
func zombiePids() []int {
	self := strconv.Itoa(os.Getpid())
	entries, err := os.ReadDir("/proc")
	if err != nil {
		return nil
	}
	var pids []int
	for _, e := range entries {
		pid, err := strconv.Atoi(e.Name())
		if err != nil {
			continue
		}
		data, err := os.ReadFile("/proc/" + e.Name() + "/stat")
		if err != nil {
			continue
		}
		// stat format: pid (comm) state ppid ... — comm may contain spaces
		// and parens, so parse from the last ')'.
		s := string(data)
		i := strings.LastIndex(s, ")")
		if i < 0 || i+2 >= len(s) {
			continue
		}
		fields := strings.Fields(s[i+1:])
		if len(fields) < 2 {
			continue
		}
		if fields[0] == "Z" && fields[1] == self {
			pids = append(pids, pid)
		}
	}
	return pids
}

// isZombie reports whether pid is still an unclaimed zombie child of ours.
func isZombie(pid int) bool {
	for _, z := range zombiePids() {
		if z == pid {
			return true
		}
	}
	return false
}

func reapOrphans() {
	pids := zombiePids()
	if len(pids) == 0 {
		return
	}
	// os/exec claims its children immediately after they exit; anything still
	// a zombie after the grace period is an orphan reparented to PID 1.
	time.Sleep(2 * time.Second)
	for _, pid := range pids {
		if !isZombie(pid) {
			continue // already claimed by os/exec
		}
		var status syscall.WaitStatus
		if wpid, err := syscall.Wait4(pid, &status, syscall.WNOHANG, nil); err == nil && wpid > 0 {
			log.Printf("reaped orphaned child pid %d", pid)
		}
	}
}

func readRequest(r io.Reader) (*Request, error) {
	br := bufio.NewReader(r)
	var length uint32
	if err := binary.Read(br, binary.BigEndian, &length); err != nil {
		return nil, err
	}
	if length > 1<<20 {
		return nil, fmt.Errorf("request too large: %d", length)
	}
	body := make([]byte, length)
	if _, err := io.ReadFull(br, body); err != nil {
		return nil, err
	}
	var req Request
	if err := json.Unmarshal(body, &req); err != nil {
		return nil, err
	}
	return &req, nil
}

func writeResponse(w io.Writer, resp Response) error {
	body, err := json.Marshal(resp)
	if err != nil {
		return err
	}
	if err := binary.Write(w, binary.BigEndian, uint32(len(body))); err != nil {
		return err
	}
	_, err = w.Write(body)
	return err
}

func writePortState(w io.Writer, state PortMapState) error {
	body, err := json.Marshal(state)
	if err != nil {
		return err
	}
	if err := binary.Write(w, binary.BigEndian, uint32(len(body))); err != nil {
		return err
	}
	_, err = w.Write(body)
	return err
}
