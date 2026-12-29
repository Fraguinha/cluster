import http.client
import json
import os
import re
import signal
import sys
import time

MODELS = json.loads({{ .Values.models | toJson | toJson }})
DEFAULT = {{ include "llm.tag" .Values.defaultModel | toJson }}
EMBEDDING = {{ eq .Values.defaultModelMode "embed" | ternary "True" "False" }}
KEEP_LOADED = {{ eq (toString .Values.server.keepAlive) "-1" | ternary "True" "False" }}
TEMPLATE = "{{ "{{ .Prompt }}" }}"
READY = "/tmp/llm-ready"
WARM = "/tmp/llm-warm"
CHUNK = 1 << 20
WATCH_INTERVAL = 30
IDLE_RELOAD = 300
UNAVAILABLE = (OSError, http.client.HTTPException)


def terminate(signum, frame):
    sys.exit(128 + signum)


def remove(path):
    try:
        os.remove(path)
    except FileNotFoundError:
        pass


def tag(model):
{{- if eq .Values.defaultModelMode "systemone" }}
    return model["alias"]
{{- else }}
    return f"{model['alias']}:latest"
{{- end }}


def shas(entries):
    return [entry["sha256"] for entry in entries or []]


def digests(entries):
    return {f"sha256:{entry['sha256']}": entry.get("name", f"{entry['sha256']}.gguf") for entry in entries or []}


def blobs(models_dir, keyword, entries):
    return {f"{keyword} {models_dir}/blobs/sha256-{sha256}" for sha256 in shas(entries)}


def directives(model):
    lines = [f"TEMPLATE {TEMPLATE}"]
    for keyword in ("renderer", "parser"):
        if model.get(keyword):
            lines.append(f"{keyword.upper()} {model[keyword]}")
    return lines + [f"PARAMETER {name} {json.dumps(value) if isinstance(value, bool) else value}" for name, value in model["parameters"].items()]


def request(method, path, body=None, headers=None):
    connection = http.client.HTTPConnection("127.0.0.1", {{ .Values.router.port }}, blocksize=CHUNK)
    try:
        connection.request(method, path, body, headers or {})
        response = connection.getresponse()
        return response.status, response.read()
    finally:
        connection.close()


def post(path, payload):
    body = json.dumps(payload, separators=(",", ":")).encode()
    return request("POST", path, body, {"Content-Type": "application/json"})


def wait_for_server():
    while True:
        try:
            if request("GET", "/api/version")[0] == 200:
                return
        except UNAVAILABLE:
            pass
        time.sleep(1)


def pinned(models_dir, model):
    status, body = post("/api/show", {"model": tag(model)})
    if status != 200:
        return False
    lines = json.loads(body).get("modelfile", "").split("\n")
    held = lambda keyword: {line for line in lines if line.startswith(f"{keyword} ")}
    files = blobs(models_dir, "FROM", model["files"])
    return (
        blobs(models_dir, "FROM", model["files"][:1]) <= held("FROM") <= files
        and all(os.path.exists(f"{models_dir}/blobs/sha256-{sha256}") for sha256 in shas(model["files"]))
        and held("DRAFT") == blobs(models_dir, "DRAFT", model.get("draftFiles"))
        and all(line in lines for line in directives(model))
    )


def adopt(models_dir, sha256):
    if request("HEAD", f"/api/blobs/sha256:{sha256}")[0] == 200:
        return
    path = f"/root/.ollama/import/{sha256}.gguf"
    if not os.path.isfile(path):
        sys.exit(f"model file {sha256} is missing")
    os.replace(path, f"{models_dir}/blobs/sha256-{sha256}")


def create(model):
    payload = {
        "model": tag(model),
        "files": {name: digest for digest, name in digests(model["files"]).items()},
        "template": TEMPLATE,
        "parameters": model["parameters"],
        "stream": False,
    }
    for keyword in ("renderer", "parser"):
        if model.get(keyword):
            payload[keyword] = model[keyword]
    if model.get("draftFiles"):
        payload["draft_files"] = {name: digest for digest, name in digests(model["draftFiles"]).items()}
    status, body = post("/api/create", payload)
    if status != 200:
        sys.exit(f"create of {tag(model)} failed: HTTP {status} {body.decode(errors='replace')}")


def field(model, name):
    value = model.get(name, "")
    return value if isinstance(value, str) else json.dumps(value)


def running():
    body = request("GET", "/api/ps")[1]
    try:
        models = json.loads(body).get("models") or []
    except ValueError:
        models = []
    return {model.get("name"): (field(model, "size"), field(model, "size_vram")) for model in models}


def offloaded(size_vram):
    return re.fullmatch("[0-9]+", size_vram) is not None and size_vram != "0"


def warm():
{{- if eq .Values.defaultModelMode "systemone" }}
    status, response = post("/v1/systemone", {
        "model": DEFAULT,
        "state": "The sky is blue.",
        "questions": {"check": {"instructions": "Is the sky blue?", "type": "choice",
                                "criteria": {"yes": "The sky is blue", "no": "The sky is not blue"}}},
    })
    if status != 200 or json.loads(response).get("answers", {}).get("check", {}).get("choice") != "yes":
        sys.exit(f"{DEFAULT} warmup failed: HTTP {status} {response.decode(errors='replace')}")
{{- else }}
    if EMBEDDING:
        status, response = post("/api/embed", {"model": DEFAULT, "input": "warmup", "keep_alive": -1 if KEEP_LOADED else 0})
    else:
        status, response = post("/api/generate", {"model": DEFAULT, "keep_alive": -1, "stream": False})
    with open(WARM, "wb") as f:
        f.write(response)
    if status != 200 or not json.loads(response).get("embeddings" if EMBEDDING else "done"):
        sys.stderr.buffer.write(response)
        sys.stderr.flush()
        sys.exit(1)
    if not KEEP_LOADED:
        return
    loaded = running()
    if DEFAULT not in loaded:
        print(f"{DEFAULT} was replaced by {', '.join(loaded) or 'nothing'} right after loading", flush=True)
        return
    size, size_vram = loaded[DEFAULT]
    print(f"{DEFAULT} loaded: size={size} size_vram={size_vram}", flush=True)
    if not EMBEDDING and not offloaded(size_vram):
        sys.exit(f"{DEFAULT} loaded without GPU offload")
{{- end }}


def bootstrap(models_dir):
    wait_for_server()
    for model in MODELS:
        if not pinned(models_dir, model):
            for sha256 in shas(model["files"]) + shas(model.get("draftFiles")):
                adopt(models_dir, sha256)
            create(model)
            if not pinned(models_dir, model):
                sys.exit(f"{tag(model)} does not resolve to its model files with the configured settings")
        for sha256 in shas(model["files"]) + shas(model.get("draftFiles")):
            remove(f"/root/.ollama/import/{sha256}.gguf")
        print(f"{tag(model)} pinned to {', '.join(shas(model['files']) + shas(model.get('draftFiles')))}", flush=True)
    warm()


def watch():
    idle_since = None
    while True:
        time.sleep(WATCH_INTERVAL)
        try:
            loaded = running()
        except UNAVAILABLE:
            continue
{{- if ne .Values.defaultModelMode "systemone" }}
        if not EMBEDDING and DEFAULT in loaded and not offloaded(loaded[DEFAULT][1]):
            sys.exit(f"{DEFAULT} is loaded without GPU offload")
{{- end }}
        if loaded or not KEEP_LOADED:
            idle_since = None
            continue
        idle_since = idle_since or time.monotonic()
        if time.monotonic() - idle_since >= IDLE_RELOAD:
            print(f"no model loaded for {IDLE_RELOAD} seconds, loading {DEFAULT}", flush=True)
            warm()
            idle_since = None


def main():
    signal.signal(signal.SIGTERM, terminate)
    signal.signal(signal.SIGINT, terminate)
    models_dir = os.environ.get("OLLAMA_MODELS", "")
    if not models_dir:
        sys.exit("OLLAMA_MODELS must be set")
    bootstrap(models_dir)
    open(READY, "w").close()
    watch()


main()
