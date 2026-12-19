NETWORK_FILE="/config/.storage/core.network"
if [ ! -f "$NETWORK_FILE" ]; then
  mkdir -p /config/.storage
  echo '{"version":1,"minor_version":1,"key":"core.network","data":{"configured_adapters":{{ .Values.network.adapters | toJson }}}}' > "$NETWORK_FILE"
fi
