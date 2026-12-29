import os

DATA_DIR = "/data"
UID = 1000
GID = 1000


def ensure_owner(path: str) -> None:
    st = os.lstat(path)
    if st.st_uid != UID or st.st_gid != GID:
        os.lchown(path, UID, GID)


def main() -> None:
    if not os.path.exists(DATA_DIR):
        return
    ensure_owner(DATA_DIR)
    for root, dirs, files in os.walk(DATA_DIR):
        for name in dirs:
            ensure_owner(os.path.join(root, name))
        for name in files:
            ensure_owner(os.path.join(root, name))


if __name__ == "__main__":
    main()
