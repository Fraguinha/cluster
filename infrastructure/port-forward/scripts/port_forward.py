import datetime
import ipaddress
import json
import os
import socket
import struct
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

STATUS_ANNOTATION = "port-forward.fraguinha.com/status"
PORTS_ANNOTATION = "port-forward.fraguinha.com/ports"
SSH_LABEL = "fraguinha.com/ssh-hostname"
CONTROL_PLANE_LABEL = "node-role.kubernetes.io/control-plane"
LOAD_BALANCER_CLASS = os.environ["LOAD_BALANCER_CLASS"]
LEASE_SECONDS = int(os.environ.get("LEASE_SECONDS", "3600"))
RENEW_INTERVAL = int(os.environ.get("RENEW_INTERVAL", "900"))
RETRY_INTERVAL = int(os.environ.get("RETRY_INTERVAL", "120"))
HEALTH_FILE = "/tmp/healthy"
KUBECTL_TIMEOUT = 30
NATPMP_PORT = 5351
SSDP_ADDR = "239.255.255.250"
SSDP_PORT = 1900
UPNP_SERVICES = (
    "urn:schemas-upnp-org:service:WANIPConnection:2",
    "urn:schemas-upnp-org:service:WANIPConnection:1",
    "urn:schemas-upnp-org:service:WANPPPConnection:1",
)
PROTO_NUMBERS = {"TCP": 6, "UDP": 17}
NATPMP_OPCODES = {"UDP": 1, "TCP": 2}


def log(message):
    stamp = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    print(f"{stamp} [port-forward] {message}", flush=True)


def touch_health():
    with open(HEALTH_FILE, "w"):
        pass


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


def get_json(*args):
    result = kubectl("get", *args, "-o", "json")
    if not result or result.returncode != 0:
        if result and result.stderr.strip():
            log(f"WARN kubectl get failed: {result.stderr.strip()}")
        return None
    return json.loads(result.stdout)


def default_gateway():
    best = None
    try:
        with open("/proc/net/route") as handle:
            next(handle, None)
            for line in handle:
                parts = line.split()
                if len(parts) < 8 or parts[1] != "00000000":
                    continue
                flags = int(parts[3], 16)
                if not (flags & 0x2):
                    continue
                metric = int(parts[6])
                gateway_int = int(parts[2], 16)
                gateway_ip = socket.inet_ntoa(struct.pack("<L", gateway_int))
                candidate = (metric, gateway_ip)
                if best is None or candidate[0] < best[0]:
                    best = candidate
    except OSError as exc:
        log(f"WARN unable to read /proc/net/route: {exc}")
        return ""
    return best[1] if best else ""


def local_ip_for(gateway):
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect((gateway, NATPMP_PORT))
        return sock.getsockname()[0]
    except OSError:
        return ""
    finally:
        sock.close()


def is_private_ipv4(value):
    try:
        addr = ipaddress.ip_address(value)
    except ValueError:
        return False
    return addr.version == 4 and addr.is_private and not addr.is_loopback


def parse_port_spec(raw):
    ports = set()
    for token in (raw or "").split(","):
        item = token.strip().lower()
        if not item:
            continue
        port_str, _, proto = item.partition("/")
        proto = (proto or "tcp").upper()
        if proto not in PROTO_NUMBERS:
            continue
        try:
            port = int(port_str)
        except ValueError:
            continue
        if 1 <= port <= 65535:
            ports.add((port, proto))
    return ports


def desired_ports(node, pods, services):
    ports = set()
    labels = node["metadata"].get("labels") or {}
    is_control_plane = CONTROL_PLANE_LABEL in labels
    if SSH_LABEL in labels:
        ports.add((22, "TCP"))
    if is_control_plane:
        for service in services:
            spec = service.get("spec") or {}
            if spec.get("type") != "LoadBalancer" or spec.get("loadBalancerClass") != LOAD_BALANCER_CLASS:
                continue
            for entry in spec.get("ports") or []:
                proto = entry.get("protocol", "TCP").upper()
                port = int(entry.get("port") or 0)
                if proto in PROTO_NUMBERS and 1 <= port <= 65535:
                    ports.add((port, proto))
    for pod in pods:
        spec = pod.get("spec") or {}
        if spec.get("nodeName") != node["metadata"]["name"]:
            continue
        annotations = pod["metadata"].get("annotations") or {}
        ports |= parse_port_spec(annotations.get(PORTS_ANNOTATION, ""))
        if is_control_plane and not spec.get("hostNetwork", False):
            for container in spec.get("containers") or []:
                for entry in container.get("ports") or []:
                    host_port = int(entry.get("hostPort") or 0)
                    proto = entry.get("protocol", "TCP").upper()
                    if proto in PROTO_NUMBERS and 1 <= host_port <= 65535:
                        ports.add((host_port, proto))
    return sorted(ports, key=lambda item: (item[0], item[1]))


def pcp_map(gateway, local_ip, port, protocol, lifetime):
    client_bytes = b"\x00" * 10 + b"\xff\xff" + socket.inet_aton(local_ip)
    nonce = os.urandom(12)
    header = struct.pack("!BBHI", 2, 1, 0, lifetime) + client_bytes
    map_body = nonce + struct.pack("!B3sHH", PROTO_NUMBERS[protocol], b"\x00\x00\x00", port, port) + b"\x00" * 16
    packet = header + map_body
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(2)
    try:
        for _ in range(2):
            sock.sendto(packet, (gateway, NATPMP_PORT))
            try:
                data, addr = sock.recvfrom(1100)
            except OSError:
                continue
            if addr[0] != gateway or len(data) < 60:
                continue
            version, opcode, _, result_code, granted = struct.unpack("!BBBBI", data[:8])
            if version == 2 and opcode == 0x81:
                if result_code == 0 and granted > 0:
                    return True, ""
                return False, f"pcp result={result_code}"
    finally:
        sock.close()
    return False, "pcp no reply"


def natpmp_map(gateway, port, protocol, lifetime):
    req_opcode = NATPMP_OPCODES[protocol]
    packet = struct.pack("!BBHHHI", 0, req_opcode, 0, port, port, lifetime)
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(2)
    try:
        for _ in range(2):
            sock.sendto(packet, (gateway, NATPMP_PORT))
            try:
                data, addr = sock.recvfrom(256)
            except OSError:
                continue
            if addr[0] != gateway or len(data) < 16:
                continue
            version, opcode, result_code, _, internal_port, external_port, granted = struct.unpack("!BBHIHHI", data[:16])
            if version == 0 and opcode == 128 + req_opcode:
                if result_code == 0 and granted > 0 and external_port == port and internal_port == port:
                    return True, ""
                return False, f"natpmp result={result_code} ext={external_port}"
    finally:
        sock.close()
    return False, "natpmp no reply"


def ssdp_locations(local_ip, gateway):
    targets = [
        "urn:schemas-upnp-org:device:InternetGatewayDevice:2",
        "urn:schemas-upnp-org:device:InternetGatewayDevice:1",
    ]
    locations = []
    seen = set()
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    sock.settimeout(2)
    try:
        sock.bind((local_ip, 0))
    except OSError:
        sock.bind(("0.0.0.0", 0))
    try:
        for st in targets:
            msg = (
                "M-SEARCH * HTTP/1.1\r\n"
                f"HOST: {SSDP_ADDR}:{SSDP_PORT}\r\n"
                'MAN: "ssdp:discover"\r\n'
                "MX: 2\r\n"
                f"ST: {st}\r\n"
                "\r\n"
            ).encode("ascii")
            sock.sendto(msg, (SSDP_ADDR, SSDP_PORT))
            sock.sendto(msg, (gateway, SSDP_PORT))
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            remaining = max(0.2, deadline - time.monotonic())
            sock.settimeout(remaining)
            try:
                data, _ = sock.recvfrom(4096)
            except OSError:
                break
            text = data.decode("utf-8", "replace")
            for line in text.split("\r\n"):
                if line.lower().startswith("location:"):
                    loc = line.split(":", 1)[1].strip()
                    if loc and loc not in seen:
                        seen.add(loc)
                        locations.append(loc)
    finally:
        sock.close()
    return locations


def find_upnp_control(local_ip, gateway):
    for location in ssdp_locations(local_ip, gateway):
        parsed = urllib.parse.urlparse(location)
        if parsed.scheme not in ("http", "https") or not is_private_ipv4(parsed.hostname or ""):
            continue
        if parsed.hostname != gateway:
            continue
        try:
            with urllib.request.urlopen(location, timeout=5) as resp:
                xml_bytes = resp.read(256 * 1024)
            root = ET.fromstring(xml_bytes)
        except Exception:
            continue
        services = {}
        for elem in root.iter():
            tag = elem.tag.split("}", 1)[-1]
            if tag != "service":
                continue
            service_type = ""
            control_url = ""
            for child in elem:
                ctag = child.tag.split("}", 1)[-1]
                if ctag == "serviceType" and child.text:
                    service_type = child.text.strip()
                elif ctag == "controlURL" and child.text:
                    control_url = child.text.strip()
            if service_type in UPNP_SERVICES and control_url:
                services[service_type] = urllib.parse.urljoin(location, control_url)
        for st in UPNP_SERVICES:
            if st in services:
                return st, services[st]
    return "", ""


def soap_post(service_type, control_url, action, inner_xml):
    body = (
        '<?xml version="1.0"?>'
        '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
        's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
        "<s:Body>"
        f'<u:{action} xmlns:u="{service_type}">'
        f"{inner_xml}"
        f"</u:{action}>"
        "</s:Body>"
        "</s:Envelope>"
    ).encode("utf-8")
    req = urllib.request.Request(
        control_url,
        data=body,
        method="POST",
        headers={
            "Content-Type": 'text/xml; charset="utf-8"',
            "SOAPAction": f'"{service_type}#{action}"',
        },
    )
    with urllib.request.urlopen(req, timeout=6) as resp:
        return resp.status, resp.read(65536).decode("utf-8", "replace")


def soap_get_specific(service_type, control_url, port, protocol):
    inner = (
        "<NewRemoteHost></NewRemoteHost>"
        f"<NewExternalPort>{port}</NewExternalPort>"
        f"<NewProtocol>{protocol}</NewProtocol>"
    )
    try:
        status, payload = soap_post(service_type, control_url, "GetSpecificPortMappingEntry", inner)
        if not (200 <= status < 300):
            return "", 0
        root = ET.fromstring(payload)
        client = ""
        internal_port = 0
        for elem in root.iter():
            tag = elem.tag.split("}", 1)[-1]
            if tag == "NewInternalClient" and elem.text:
                client = elem.text.strip()
            elif tag == "NewInternalPort" and elem.text:
                internal_port = int(elem.text.strip())
        return client, internal_port
    except Exception:
        return "", 0


def soap_add_mapping(service_type, control_url, local_ip, port, protocol, description, lease_duration):
    inner = (
        "<NewRemoteHost></NewRemoteHost>"
        f"<NewExternalPort>{port}</NewExternalPort>"
        f"<NewProtocol>{protocol}</NewProtocol>"
        f"<NewInternalPort>{port}</NewInternalPort>"
        f"<NewInternalClient>{local_ip}</NewInternalClient>"
        "<NewEnabled>1</NewEnabled>"
        f"<NewPortMappingDescription>{description}</NewPortMappingDescription>"
        f"<NewLeaseDuration>{lease_duration}</NewLeaseDuration>"
    )
    try:
        status, _ = soap_post(service_type, control_url, "AddPortMapping", inner)
        return 200 <= status < 300, ""
    except urllib.error.HTTPError as exc:
        detail = exc.read(8192).decode("utf-8", "replace")
        if lease_duration != 0 and "<errorCode>725</errorCode>" in detail:
            return soap_add_mapping(service_type, control_url, local_ip, port, protocol, description, 0)
        if "<errorCode>718</errorCode>" in detail:
            owner, internal_port = soap_get_specific(service_type, control_url, port, protocol)
            if owner == local_ip and internal_port == port:
                return True, ""
            return False, f"upnp conflict owner={owner or 'unknown'}:{internal_port}"
        return False, f"upnp http={exc.code}"
    except Exception as exc:
        return False, f"upnp {exc}"


def patch_status(node_name, status):
    payload = json.dumps(status, sort_keys=True, separators=(",", ":"))
    result = kubectl("annotate", "node", node_name, "--overwrite", f"{STATUS_ANNOTATION}={payload}")
    if not result or result.returncode != 0:
        detail = result.stderr.strip() if result and result.stderr else "unknown error"
        log(f"WARN failed to annotate node {node_name}: {detail}")


def reconcile(node_name, cached_upnp):
    node = get_json("node", node_name)
    if node is None:
        return cached_upnp, False
    gateway = default_gateway()
    local_ip = local_ip_for(gateway) if gateway else ""
    if not is_private_ipv4(gateway) or not is_private_ipv4(local_ip):
        log(f"skipping {node_name}: gateway={gateway or '<none>'} local={local_ip or '<none>'} is not a private LAN")
        patch_status(node_name, {"at": int(time.time()), "gateway": gateway, "localIp": local_ip, "mappings": {}, "skipped": True})
        return ("", "", ""), True
    pods_doc = get_json("pods", "--all-namespaces", f"--field-selector=spec.nodeName={node_name}")
    services_doc = get_json("services", "--all-namespaces")
    if pods_doc is None or services_doc is None:
        return cached_upnp, False
    ports = desired_ports(node, pods_doc.get("items") or [], services_doc.get("items") or [])
    if not ports:
        patch_status(node_name, {"at": int(time.time()), "gateway": gateway, "localIp": local_ip, "mappings": {}, "errors": {}})
        return cached_upnp, True

    upnp_gw, service_type, control_url = cached_upnp
    if upnp_gw != gateway:
        service_type, control_url = "", ""
    upnp_searched = False

    mappings = {}
    errors = {}
    for port, proto in ports:
        key = f"{port}/{proto.lower()}"
        ok, pcp_err = pcp_map(gateway, local_ip, port, proto, LEASE_SECONDS)
        if ok:
            mappings[key] = "pcp"
            continue
        ok, natpmp_err = natpmp_map(gateway, port, proto, LEASE_SECONDS)
        if ok:
            mappings[key] = "nat-pmp"
            continue
        if not control_url and not upnp_searched:
            service_type, control_url = find_upnp_control(local_ip, gateway)
            upnp_searched = True
            if control_url:
                cached_upnp = (gateway, service_type, control_url)
        if control_url:
            desc = f"k8s-{node_name}-{port}-{proto.lower()}"[:64]
            ok, upnp_err = soap_add_mapping(service_type, control_url, local_ip, port, proto, desc, LEASE_SECONDS)
            if ok:
                mappings[key] = "upnp"
                continue
            errors[key] = "; ".join([pcp_err, natpmp_err, upnp_err])
        else:
            errors[key] = "; ".join([pcp_err, natpmp_err, "upnp not found"])

    patch_status(node_name, {"at": int(time.time()), "gateway": gateway, "localIp": local_ip, "mappings": mappings, "errors": errors})
    if errors:
        log(f"WARN {node_name} (gw={gateway}, local={local_ip}): mapped={mappings} errors={errors}")
    else:
        log(f"{node_name} (gw={gateway}, local={local_ip}): mapped={mappings}")
    return cached_upnp, not errors


def main():
    node_name = os.environ["NODE_NAME"]
    log(f"started (node={node_name}, lease={LEASE_SECONDS}s, renew={RENEW_INTERVAL}s)")
    cached_upnp = ("", "", "")
    while True:
        all_ok = False
        try:
            cached_upnp, all_ok = reconcile(node_name, cached_upnp)
            touch_health()
        except Exception as exc:
            log(f"WARN iteration failed: {exc}")
        time.sleep(RENEW_INTERVAL if all_ok else RETRY_INTERVAL)


if __name__ == "__main__":
    main()
