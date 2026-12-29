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
HUB_DIR = "/home/ubuntu/.cache/huggingface/hub"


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


def chown_tree(root, uid, gid):
    os.chown(root, uid, gid)
    for dirpath, dirnames, filenames in os.walk(root):
        for name in dirnames:
            os.chown(os.path.join(dirpath, name), uid, gid)
        for name in filenames:
            os.chown(os.path.join(dirpath, name), uid, gid, follow_symlinks=False)


def prepare_model(model):
    repo = model["repo"]
    revision = model["revision"]
    repo_dir = os.path.join(HUB_DIR, f"models--{repo.replace('/', '--')}")
    blobs_dir = os.path.join(repo_dir, "blobs")
    refs_dir = os.path.join(repo_dir, "refs")
    snap_dir = os.path.join(repo_dir, "snapshots", revision)
    os.makedirs(blobs_dir, exist_ok=True)
    os.makedirs(refs_dir, exist_ok=True)
    os.makedirs(snap_dir, exist_ok=True)

    for entry in model["files"]:
        name = entry["name"]
        blob = entry["blob"]
        sha256 = entry["sha256"]
        url = entry["url"]
        blob_path = os.path.join(blobs_dir, blob)
        partial_path = f"{blob_path}.partial"
        if not (os.path.isfile(blob_path) and sha256_matches(blob_path, sha256)):
            remove(blob_path)
            if not download(url, partial_path):
                return False
            if not sha256_matches(partial_path, sha256):
                remove(partial_path)
                print(f"downloaded {name} does not match sha256 {sha256}", file=sys.stderr)
                return False
            os.replace(partial_path, blob_path)
            os.chmod(blob_path, 0o644)
            print(f"{repo}/{name} downloaded and verified", flush=True)
        link_path = os.path.join(snap_dir, name)
        target = os.path.join("..", "..", "blobs", blob)
        if os.path.islink(link_path) or os.path.exists(link_path):
            os.unlink(link_path)
        os.symlink(target, link_path)

    with open(os.path.join(refs_dir, "main"), "w", encoding="utf-8") as f:
        f.write(revision)
    chown_tree(repo_dir, 1000, 1000)
    return True


def main():
    models = json.loads(require("WHISPER_MODELS"))
    os.makedirs(HUB_DIR, exist_ok=True)
    return 0 if all(prepare_model(model) for model in models) else 1


sys.exit(main())
