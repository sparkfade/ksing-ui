#!/usr/bin/env bash
# Generate a self-signed certificate imitating the supplied domain's TLS metadata.
# Usage: bash faketls.sh <domain> [output-directory]
set -euo pipefail
umask 077

DOMAIN="${1:-}"
CERT_DIR="${2:-/data}"
[[ "$DOMAIN" =~ ^[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?)+$ ]] || {
  echo "请输入有效的目标域名（不含协议、路径或端口）" >&2
  exit 2
}
for cmd in openssl python3; do
  command -v "$cmd" >/dev/null 2>&1 || { echo "缺少命令: $cmd" >&2; exit 1; }
done

WORK="$(mktemp -d)"
trap 'rm -rf -- "$WORK"' EXIT
mkdir -p "$CERT_DIR"

DNS_JSON="$(python3 - "$DOMAIN" <<'PY'
import json, socket, sys
try:
    records = socket.getaddrinfo(sys.argv[1], 443, type=socket.SOCK_STREAM)
    print(json.dumps(sorted({r[4][0] for r in records})))
except OSError as e:
    print('DNS resolution failed: ' + str(e), file=sys.stderr)
    raise SystemExit(1)
PY
)"
python3 - "$DOMAIN" "$DNS_JSON" <<'PY'
import json, sys
print('DNS A/AAAA: ' + ', '.join(json.loads(sys.argv[2])))
PY
fetch_leaf() {
  timeout 15 openssl s_client -connect "${DOMAIN}:443" -servername "$DOMAIN" -showcerts < /dev/null 2>/dev/null \
    | awk '/-----BEGIN CERTIFICATE-----/{n++} n==1{print} /-----END CERTIFICATE-----/{if(n==1) exit}'
}
LEAF="$(fetch_leaf || true)"
FETCHED_SERIAL=""
FETCHED_SANS=()
if [[ -n "$LEAF" ]]; then
  printf '%s\n' "$LEAF" > "$WORK/upstream.pem"
  FETCHED_SERIAL="$(openssl x509 -in "$WORK/upstream.pem" -noout -serial | cut -d= -f2)"
  RAW_SANS="$(openssl x509 -in "$WORK/upstream.pem" -noout -ext subjectAltName 2>/dev/null \
    | grep -v 'Subject Alternative Name' | tr -d ' ' | tr ',' '\n' | sed -n 's/^DNS://p' | sed '/^$/d' || true)"
  mapfile -t FETCHED_SANS < <(printf '%s\n' "$RAW_SANS" | awk 'NF && $0 !~ /[\n\r]/ {if (!seen[$0]++) print}')
else
  echo "无法读取目标域名证书，将使用随机序列号和目标域名 SAN" >&2
fi
[[ "$FETCHED_SERIAL" =~ ^[0-9A-Fa-f]+$ ]] || FETCHED_SERIAL=""
GENERATED_SERIAL="${FETCHED_SERIAL:-$(openssl rand -hex 16)}"
SANS=("${FETCHED_SANS[@]}")
[[ ${#SANS[@]} -gt 0 ]] || SANS=("$DOMAIN")

echo "Fetched Serial: ${FETCHED_SERIAL:-未获取（将使用随机序列号）}"
echo "Fetched SANs:"
if [[ ${#FETCHED_SANS[@]} -gt 0 ]]; then
  for i in "${!FETCHED_SANS[@]}"; do
    printf '  DNS.%d = %s\n' "$((i+1))" "${FETCHED_SANS[$i]}"
  done
else
  echo "  未获取（将使用目标域名 ${DOMAIN}）"
fi

cat > "$WORK/cert.cnf" <<EOF
[req]
prompt = no
distinguished_name = dn
x509_extensions = v3_req
[dn]
CN = $DOMAIN
[v3_req]
subjectAltName = @alt_names
keyUsage = critical, digitalSignature, keyEncipherment
extendedKeyUsage = serverAuth
[alt_names]
EOF
for i in "${!SANS[@]}"; do
  value="${SANS[$i]}"
  [[ "$value" =~ ^[A-Za-z0-9.*_-]+$ ]] || { echo "目标证书包含不支持的 SAN，已停止" >&2; exit 1; }
  printf 'DNS.%d = %s\n' "$((i+1))" "$value" >> "$WORK/cert.cnf"
done
openssl req -x509 -nodes -newkey rsa:2048 -keyout "$WORK/cert.key" -out "$WORK/cert.pem" \
  -days 3650 -set_serial "0x$GENERATED_SERIAL" -config "$WORK/cert.cnf"
chmod 600 "$WORK/cert.key"
openssl x509 -in "$WORK/cert.pem" -noout -checkhost "$DOMAIN" >/dev/null

PIN="$(openssl x509 -in "$WORK/cert.pem" -pubkey -noout | openssl pkey -pubin -outform DER 2>/dev/null \
  | openssl dgst -sha256 -binary | openssl base64 -A)"
[[ "$PIN" =~ ^[A-Za-z0-9+/]{43}=$ ]] || { echo "生成 SPKI pin 失败" >&2; exit 1; }
mkdir -p "$CERT_DIR"
# Atomic replacement only after all generation and verification steps succeed.
mv -f "$WORK/cert.pem" "$CERT_DIR/cert.pem"
mv -f "$WORK/cert.key" "$CERT_DIR/key.pem"
chmod 644 "$CERT_DIR/cert.pem"
chmod 600 "$CERT_DIR/key.pem"

python3 - "$DOMAIN" "$DNS_JSON" "$PIN" "$CERT_DIR" "$FETCHED_SERIAL" "${FETCHED_SANS[@]}" <<'PY'
import json, os, sys, tempfile
domain, dns, pin, directory, fetched_serial = sys.argv[1:6]
fetched_sans = sys.argv[6:]
fd, tmp = tempfile.mkstemp(prefix='.faketls-', dir=directory)
with os.fdopen(fd, 'w') as f:
    json.dump({'domain': domain, 'dns': json.loads(dns), 'spki_pin': pin,
               'fetched_serial': fetched_serial, 'fetched_sans': fetched_sans}, f)
    f.write('\n')
os.replace(tmp, os.path.join(directory, 'faketls.json'))
print('SPKI pin: sha256//' + pin)
print('证书已生成: ' + directory)
PY
