import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.request

CHUNK = 1 << 20
RETRIES = 10
RETRY_DELAY = 5
TIMEOUT = 300
DIRECTORY = "/root/.ollama/import"


def require(name):
    value = os.environ.get(name, "")
    if not value:
        print(f"{sys.argv[0]}: {name}: parameter not set or null", file=sys.stderr)
        sys.exit(2)
    return value


def remove(path):
    try:
        os.remove(path)
    except FileNotFoundError:
        pass


def sha256_matches(path, expected):
    digest = hashlib.sha256()
    try:
        with open(path, "rb") as f:
            while chunk := f.read(CHUNK):
                digest.update(chunk)
    except OSError:
        return False
    return digest.hexdigest() == expected.lower()


def fetch(url, path):
    offset = os.path.getsize(path) if os.path.isfile(path) else 0
    headers = {"Range": f"bytes={offset}-"} if offset else {}
    try:
        response = urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=TIMEOUT)
    except urllib.error.HTTPError as e:
        e.close()
        if e.code == 416 and offset:
            return
        raise
    with response:
        if response.status == 206 and offset:
            content_range = response.headers.get("Content-Range", "")
            if not content_range.startswith(f"bytes {offset}-"):
                raise ValueError(f"unexpected Content-Range {content_range!r} for resume offset {offset}")
            mode = "ab"
        elif response.status == 200:
            mode = "wb"
        else:
            raise ValueError(f"unexpected HTTP status {response.status}")
        with open(path, mode) as f:
            while chunk := response.read(CHUNK):
                f.write(chunk)
        if response.length:
            raise ValueError(f"transfer closed with {response.length} bytes remaining to read")


def download(url, path):
    for retries_left in range(RETRIES, -1, -1):
        try:
            fetch(url, path)
            return True
        except Exception as e:
            error = f"{type(e).__name__}: {e}"
            if not retries_left:
                print(f"download of {url} failed: {error}", file=sys.stderr)
                return False
            print(f"Warning: {error}. Will retry in {RETRY_DELAY} seconds. {retries_left} retries left.", file=sys.stderr)
            time.sleep(RETRY_DELAY)


def prepare(url, sha256):
    blob = f"/root/.ollama/models/blobs/sha256-{sha256}"
    file = f"{DIRECTORY}/{sha256}.gguf"
    partial = f"{file}.partial"
    if os.path.exists(blob):
        print(f"model blob {sha256} already present", flush=True)
        return True
    if os.path.isfile(file):
        print(f"model file {sha256} already downloaded", flush=True)
        return True
    if not download(url, partial):
        return False
    if not sha256_matches(partial, sha256):
        remove(partial)
        print(f"downloaded model does not match sha256 {sha256}", file=sys.stderr)
        return False
    os.replace(partial, file)
    print(f"model file {sha256} downloaded and verified", flush=True)
    return True


def prune(files):
    wanted = {f"{file['sha256']}.gguf" for file in files}
    for name in os.listdir(DIRECTORY):
        if name.removesuffix(".partial") not in wanted:
            remove(f"{DIRECTORY}/{name}")
            print(f"removed stale import file {name}", flush=True)


def main():
    files = json.loads(require("MODEL_FILES"))
    os.makedirs(DIRECTORY, exist_ok=True)
    prune(files)
    return 0 if all(prepare(file["url"], file["sha256"]) for file in files) else 1


sys.exit(main())
