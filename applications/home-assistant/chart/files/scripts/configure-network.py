import json
import pathlib

network_file = pathlib.Path("/config/.storage/core.network")
if not network_file.exists():
    network_file.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": 1,
        "minor_version": 1,
        "key": "core.network",
        "data": {"configured_adapters": json.loads({{ .Values.network.adapters | toJson | toJson }})},
    }
    network_file.write_text(json.dumps(payload))
