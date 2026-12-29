import datetime
import ipaddress
import json
import os
import subprocess
import time

LOAD_BALANCER_CLASS = os.environ["LOAD_BALANCER_CLASS"]
PROBE_MAX_AGE = float(os.environ["PROBE_MAX_AGE"])
MIN_FAILING_SOURCES = 2
PROBES_ANNOTATION = "node-external-ip.fraguinha.com/probes"
SERVICE_NAME_LABEL = "kubernetes.io/service-name"
MANAGED_BY_LABEL = "endpointslice.kubernetes.io/managed-by"
NODE_NAME_ANNOTATION = "node-ip-load-balancer.fraguinha.com/node-name"
MANAGED_BY_VALUE = "node-ip-load-balancer.fraguinha.com"
HEALTH_FILE = "/tmp/healthy"
KUBECTL_TIMEOUT = 30
MAX_FUTURE_SKEW = 60


def log(message):
    stamp = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    print(f"{stamp} [controller] {message}", flush=True)


def touch_health():
    with open(HEALTH_FILE, "w"):
        pass


def kubectl(*args):
    return subprocess.run(
        ["kubectl", *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",
        timeout=KUBECTL_TIMEOUT,
    )


def items(*args):
    result = kubectl("get", *args, "-o", "json")
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip())
    return json.loads(result.stdout)["items"]


def ready(node):
    conditions = (node.get("status") or {}).get("conditions") or []
    return any(c.get("type") == "Ready" and c.get("status") == "True" for c in conditions)


def external_ips(node):
    addresses = []
    for address in (node.get("status") or {}).get("addresses") or []:
        if address.get("type") != "ExternalIP":
            continue
        try:
            value = ipaddress.ip_address(address.get("address", ""))
        except ValueError:
            continue
        if value.is_global:
            addresses.append(value)
    return addresses


def endpoint_nodes(slices, namespace, name):
    hosts = set()
    for endpoint_slice in slices:
        metadata = endpoint_slice["metadata"]
        if metadata["namespace"] != namespace or (metadata.get("labels") or {}).get(SERVICE_NAME_LABEL) != name:
            continue
        for endpoint in endpoint_slice.get("endpoints") or []:
            if endpoint.get("nodeName") and (endpoint.get("conditions") or {}).get("ready"):
                hosts.add(endpoint["nodeName"])
    return hosts


def probe_reports(nodes):
    now = time.time()
    reports = []
    for node in nodes.values():
        raw = (node["metadata"].get("annotations") or {}).get(PROBES_ANNOTATION)
        if not raw:
            continue
        try:
            report = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(report, dict):
            continue
        reported_at = report.get("at")
        source = report.get("source")
        results = report.get("results")
        if (
            not isinstance(reported_at, (int, float))
            or isinstance(reported_at, bool)
            or not isinstance(source, str)
            or not isinstance(results, dict)
        ):
            continue
        age = now - reported_at
        if -MAX_FUTURE_SKEW <= age <= PROBE_MAX_AGE:
            reports.append(report)
    return reports


def unreachable(address, ports, reports):
    for port, protocol in ports:
        target = f"{address}:{port}/udp" if protocol == "UDP" else f"{address}:{port}"
        verdicts = {
            report["source"]: report["results"][target]
            for report in reports
            if report.get("source") != str(address) and target in (report.get("results") or {})
        }
        if len(verdicts) >= MIN_FAILING_SOURCES and not any(verdicts.values()):
            return True
    return False


def internal_ipv4(node):
    for address in (node.get("status") or {}).get("addresses") or []:
        if address.get("type") != "InternalIP":
            continue
        try:
            value = ipaddress.ip_address(address.get("address", ""))
        except ValueError:
            continue
        if value.version == 4:
            return str(value)
    return ""


def reconcile_node_endpoints(all_services, nodes, slices):
    existing = {
        (s["metadata"]["namespace"], s["metadata"]["name"]): s
        for s in slices
    }
    for service in all_services:
        node_name = (service["metadata"].get("annotations") or {}).get(NODE_NAME_ANNOTATION, "").strip()
        if not node_name:
            continue
        namespace, name = service["metadata"]["namespace"], service["metadata"]["name"]
        node = nodes.get(node_name)
        if not node:
            log(f"WARN {namespace}/{name}: node {node_name} not found")
            continue
        ip = internal_ipv4(node)
        if not ip:
            log(f"WARN {namespace}/{name}: node {node_name} has no IPv4 InternalIP")
            continue
        ports = [
            {
                "name": port.get("name", ""),
                "port": port.get("targetPort") if isinstance(port.get("targetPort"), int) else port["port"],
                "protocol": port.get("protocol", "TCP").upper(),
            }
            for port in service["spec"].get("ports") or []
        ]
        slice_name = f"{name}-node"
        endpoints = [{"addresses": [ip], "conditions": {"ready": ready(node)}, "nodeName": node_name}]
        current = existing.get((namespace, slice_name))
        if current is None:
            manifest = {
                "apiVersion": "discovery.k8s.io/v1",
                "kind": "EndpointSlice",
                "metadata": {
                    "name": slice_name,
                    "namespace": namespace,
                    "labels": {
                        SERVICE_NAME_LABEL: name,
                        MANAGED_BY_LABEL: MANAGED_BY_VALUE,
                    },
                },
                "addressType": "IPv4",
                "ports": ports,
                "endpoints": endpoints,
            }
            result = subprocess.run(
                ["kubectl", "create", "-f", "-"],
                input=json.dumps(manifest),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                errors="replace",
                timeout=KUBECTL_TIMEOUT,
            )
            if result.returncode != 0:
                log(f"WARN {namespace}/{slice_name}: EndpointSlice create failed: {result.stderr.strip()}")
            else:
                log(f"{namespace}/{slice_name}: created pointing to {node_name} ({ip})")
        elif current.get("endpoints") != endpoints or current.get("ports") != ports:
            patch = json.dumps({"endpoints": endpoints, "ports": ports})
            result = kubectl("patch", "endpointslice", slice_name, "-n", namespace, "--type=merge", "-p", patch)
            if result.returncode != 0:
                log(f"WARN {namespace}/{slice_name}: EndpointSlice patch failed: {result.stderr.strip()}")
            else:
                log(f"{namespace}/{slice_name}: updated to {node_name} ({ip}, ready={ready(node)})")


def reconcile():
    all_services = items("services", "--all-namespaces")
    nodes = {node["metadata"]["name"]: node for node in items("nodes")}
    slices = items("endpointslices.discovery.k8s.io", "--all-namespaces", "-l", SERVICE_NAME_LABEL)
    reconcile_node_endpoints(all_services, nodes, slices)
    services = [
        service for service in all_services
        if service["spec"].get("type") == "LoadBalancer" and service["spec"].get("loadBalancerClass") == LOAD_BALANCER_CLASS
    ]
    if not services:
        return
    reports = probe_reports(nodes)
    for service in services:
        namespace, name = service["metadata"]["namespace"], service["metadata"]["name"]
        ports = sorted({
            (port["port"], port.get("protocol", "TCP").upper())
            for port in service["spec"].get("ports") or []
            if port.get("protocol", "TCP").upper() in ("TCP", "UDP")
        })
        candidates = {
            address
            for host in endpoint_nodes(slices, namespace, name)
            if host in nodes and ready(nodes[host])
            for address in external_ips(nodes[host])
        }
        if not candidates:
            log(f"WARN {namespace}/{name}: no Ready node with an external IP serves it; leaving status unchanged")
            continue
        dropped = {address for address in candidates if unreachable(address, ports, reports)}
        addresses = candidates - dropped
        if not addresses:
            log(f"WARN {namespace}/{name}: every external IP failed its reachability probes; leaving status unchanged")
            continue
        ips = [str(address) for address in sorted(addresses, key=lambda address: (address.version, address))]
        desired = [{"ip": ip, "ipMode": "Proxy"} for ip in ips]
        if ((service.get("status") or {}).get("loadBalancer") or {}).get("ingress") == desired:
            continue
        patch = json.dumps({"status": {"loadBalancer": {"ingress": desired}}})
        result = kubectl("patch", "service", name, "-n", namespace, "--subresource=status", "--type=merge", "-p", patch)
        if result.returncode != 0:
            log(f"WARN {namespace}/{name}: status update failed: {result.stderr.strip()}")
        elif dropped:
            unreachable_ips = ", ".join(str(address) for address in sorted(dropped, key=lambda address: (address.version, address)))
            log(f"{namespace}/{name}: {', '.join(ips)} (unreachable from other networks: {unreachable_ips})")
        else:
            log(f"{namespace}/{name}: {', '.join(ips)}")


def main():
    interval = float(os.environ["INTERVAL"])
    log(f"started (class={LOAD_BALANCER_CLASS}, interval={os.environ['INTERVAL']}s, probe max age={os.environ['PROBE_MAX_AGE']}s)")
    while True:
        try:
            reconcile()
            touch_health()
        except Exception as exc:
            log(f"WARN iteration failed: {exc}")
        time.sleep(interval)


if __name__ == "__main__":
    main()
