import json
import os
import pathlib
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

ENDPOINT = os.environ["GARAGE_ADMIN_ENDPOINT"]
TOKEN = os.environ["GARAGE_ADMIN_TOKEN"]
SECRETS_DIR = pathlib.Path(os.environ.get("SECRETS_DIR", "/secrets"))
WAIT_SECONDS = 120


def wait_reachable():
    endpoint = urllib.parse.urlsplit(ENDPOINT)
    address = (endpoint.hostname, endpoint.port or {"http": 80, "https": 443}.get(endpoint.scheme))
    if not address[0] or address[1] is None:
        sys.exit(f"Invalid Garage admin endpoint scheme: {endpoint.scheme}")
    deadline = time.monotonic() + WAIT_SECONDS
    while True:
        try:
            socket.create_connection(address, timeout=5).close()
            return
        except OSError as error:
            if time.monotonic() >= deadline:
                sys.exit(f"Garage admin API at {address[0]}:{address[1]} unreachable: {error}")
            print(f"Waiting for the Garage admin API at {address[0]}:{address[1]}: {error}", flush=True)
            time.sleep(2)


def admin(method, path, body=None):
    request = urllib.request.Request(
        ENDPOINT + path,
        method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return None
        sys.exit(f"{method} {path} failed with {error.code}")


def import_key(app_dir):
    name = f"{app_dir.name}-key"
    access_key = (app_dir / "S3_ACCESS_KEY").read_text().strip()
    secret_key = (app_dir / "S3_SECRET_KEY").read_text().strip()
    key_id = urllib.parse.quote(access_key, safe="")
    key = admin("GET", f"/v2/GetKeyInfo?id={key_id}&showSecretKey=true")
    if key is None:
        admin("POST", "/v2/ImportKey", {"accessKeyId": access_key, "secretAccessKey": secret_key, "name": name})
    elif key["secretAccessKey"] != secret_key:
        sys.exit(f"Key {name} exists with a different secret")
    admin("POST", f"/v2/UpdateKey?id={key_id}", {"name": name, "allow": {"createBucket": True}})
    print(f"Key {name} {'present' if key else 'imported'}, bucket creation allowed", flush=True)


wait_reachable()
entries = sorted(path for path in SECRETS_DIR.iterdir() if path.is_dir())
if not entries:
    sys.exit(f"No key directories found under {SECRETS_DIR}")
for entry in entries:
    import_key(entry)
