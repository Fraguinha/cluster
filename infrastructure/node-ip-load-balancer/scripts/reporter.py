import concurrent.futures
import datetime
import http.client
import ipaddress
import json
import os
import random
import socket
import ssl
import subprocess
import time
import urllib.request

ANNOTATION = "k3s.io/external-ip"
PROBES_ANNOTATION = "node-external-ip.fraguinha.com/probes"
LOAD_BALANCER_CLASS = os.environ["LOAD_BALANCER_CLASS"]
TRACE_URL = "https://cloudflare.com/cdn-cgi/trace"
PROBE_TIMEOUT = 5
PROBE_WORKERS = 8
KUBECTL_TIMEOUT = 30
HEALTH_FILE = "/tmp/healthy"


def log(message):
    stamp = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    print(f"{stamp} [reporter] {message}", flush=True)


def touch_health():
    with open(HEALTH_FILE, "w"):
        pass


def connect_ipv4(host, port, timeout):
    error = OSError(f"no IPv4 address for {host}")
    for family, kind, proto, _, address in socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM):
        sock = socket.socket(family, kind, proto)
        try:
            sock.settimeout(timeout)
            sock.connect(address)
            return sock
        except OSError as exc:
            sock.close()
            error = exc
    raise error


class IPv4HTTPSConnection(http.client.HTTPSConnection):
    def connect(self):
        sock = connect_ipv4(self.host, self.port, self.timeout)
        self.sock = ssl.create_default_context().wrap_socket(sock, server_hostname=self.host)


class IPv4HTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(IPv4HTTPSConnection, req)


class NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


OPENER = urllib.request.build_opener(IPv4HTTPSHandler, NoRedirectHandler)


def public_ip():
    try:
        with OPENER.open(TRACE_URL, timeout=10) as response:
            body = response.read().decode("utf-8", "replace")
    except Exception:
        return ""
    value = "".join(line[3:] for line in body.split("\n") if line.startswith("ip="))
    return "".join(value.split())


def global_ipv4(value):
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return False
    return address.version == 4 and address.is_global


def kubectl(*args):
    try:
        return subprocess.run(
            ["kubectl", *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            timeout=KUBECTL_TIMEOUT,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        log(f"WARN kubectl {args[0] if args else ''} failed: {exc}")
        return None


def items(*args):
    result = kubectl("get", *args, "-o", "json")
    if not result or result.returncode != 0:
        if result and result.stderr.strip():
            log(f"WARN kubectl get failed: {result.stderr.strip()}")
        return None
    return json.loads(result.stdout)["items"]


def probe_targets(nodes, services, own_ip):
    ports = sorted({
        (port["port"], port.get("protocol", "TCP").upper())
        for service in services
        if service["spec"].get("type") == "LoadBalancer" and service["spec"].get("loadBalancerClass") == LOAD_BALANCER_CLASS
        for port in service["spec"].get("ports") or []
        if port.get("protocol", "TCP").upper() in ("TCP", "UDP")
    })
    addresses = sorted({
        address["address"]
        for node in nodes
        for address in (node.get("status") or {}).get("addresses") or []
        if address.get("type") == "ExternalIP" and global_ipv4(address.get("address", "")) and address["address"] != own_ip
    }, key=ipaddress.ip_address)
    return [
        f"{address}:{port}/udp" if protocol == "UDP" else f"{address}:{port}"
        for address in addresses
        for port, protocol in ports
    ]


def reachable_udp(host, port):
    dcid = os.urandom(8)
    scid = os.urandom(8)
    packet = (bytes([0xC0, 0x0A, 0x0A, 0x0A, 0x0A, len(dcid)]) + dcid + bytes([len(scid)]) + scid).ljust(1200, b"\x00")
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(PROBE_TIMEOUT)
    try:
        sock.sendto(packet, (host, port))
        data, _ = sock.recvfrom(2048)
        return len(data) >= 5 and (data[0] & 0x80) != 0 and data[1:5] == b"\x00\x00\x00\x00"
    except OSError:
        return False
    finally:
        sock.close()


def reachable(target):
    if target.endswith("/udp"):
        host, port = target[:-4].rsplit(":", 1)
        return reachable_udp(host, int(port))
    host, port = target.rsplit(":", 1)
    try:
        socket.create_connection((host, int(port)), timeout=PROBE_TIMEOUT).close()
        return True
    except OSError:
        return False


def previous_results(annotations):
    try:
        return json.loads(annotations.get(PROBES_ANNOTATION, "{}")).get("results") or {}
    except ValueError:
        return {}


def reconcile(node):
    ip = public_ip()
    if not global_ipv4(ip):
        log(f"WARN could not resolve public IP (got: '{ip or '<empty>'}')")
        return
    nodes = items("nodes")
    services = items("services", "--all-namespaces")
    if nodes is None or services is None:
        log("WARN could not read nodes or services")
        return
    own = next((item for item in nodes if item["metadata"]["name"] == node), None)
    if own is None:
        log("WARN could not find the node")
        return
    annotations = own["metadata"].get("annotations") or {}
    current = annotations.get(ANNOTATION, "")
    targets = probe_targets(nodes, services, ip)
    with concurrent.futures.ThreadPoolExecutor(PROBE_WORKERS) as pool:
        results = dict(zip(targets, pool.map(reachable, targets)))
    report = json.dumps({"source": ip, "at": int(time.time()), "results": results}, sort_keys=True, separators=(",", ":"))
    updates = [f"{PROBES_ANNOTATION}={report}"]
    if ip != current:
        updates.append(f"{ANNOTATION}={ip}")
    result = kubectl("annotate", "node", node, "--overwrite", *updates)
    if not result or result.returncode != 0:
        detail = f": {result.stderr.strip()}" if result and result.stderr.strip() else ""
        log(f"WARN failed to annotate node with {ip} and its probe results{detail}")
        return
    if ip != current:
        log(f"external IP changed: {current or '<none>'} -> {ip}")
    previous = previous_results(annotations)
    for target, ok in results.items():
        if previous.get(target) != ok:
            log(f"{target} {'reachable' if ok else 'unreachable'} from {ip}")


def main():
    node = os.environ["NODE_NAME"]
    interval = os.environ["INTERVAL"]
    delay = float(interval)
    log(f"started (node={node}, source=cloudflare/cdn-cgi/trace, interval={interval}s)")
    touch_health()
    time.sleep(random.randrange(30))
    while True:
        try:
            reconcile(node)
            touch_health()
        except Exception as exc:
            log(f"WARN iteration failed: {exc}")
        time.sleep(delay)


if __name__ == "__main__":
    main()
