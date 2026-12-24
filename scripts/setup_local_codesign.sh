#!/usr/bin/env bash
# Creates (idempotently) a persistent local self-signed Code Signing certificate ("OmniPilot Local Dev")
# in the current user's macOS Login Keychain so rebuilding OmniPilot.app / OmniPilotVoice.app keeps
# a stable Designated Requirement (Bundle ID + Cert SHA-1) instead of changing ad-hoc CDHash on every build.
# Zero private key material is left on disk; temp files are shredded on exit.
set -euo pipefail

if [[ "$(uname -s)" != "Darwin" ]]; then
  echo "macOS only." >&2
  exit 1
fi

CERT_NAME="${OMNI_CODESIGN_IDENTITY:-OmniPilot Local Dev}"
KEYCHAIN="${HOME}/Library/Keychains/login.keychain-db"
DO_TRUST="0"
if [[ "${1:-}" == "--trust" ]]; then
  DO_TRUST="1"
fi

trust_existing_cert() {
  local tmp_pem
  tmp_pem="$(mktemp)"
  security find-certificate -c "${CERT_NAME}" -p "${KEYCHAIN}" > "${tmp_pem}"
  if security dump-trust-settings -d 2>/dev/null | grep -Fq "${CERT_NAME}"; then
    echo "Certificate '${CERT_NAME}' is already in System Admin Trust (-d) for root tccd."
    rm -f "${tmp_pem}"
    return 0
  fi
  if [[ "${DO_TRUST}" == "1" ]]; then
    echo "Installing '${CERT_NAME}' into /Library/Keychains/System.keychain Admin Trust (-d) so root tccd accepts Accessibility & Screen Recording..."
    sudo security add-trusted-cert -d -r trustRoot -p codeSign -k /Library/Keychains/System.keychain "${tmp_pem}"
    security dump-trust-settings -d | grep -F "${CERT_NAME}"
  else
    echo "NOTE: '${CERT_NAME}' is not yet in System Admin Trust (-d); build_macos_app.sh will safely use ad-hoc signing."
    echo "To enable persistent signing across rebuilds, run: bash scripts/setup_local_codesign.sh --trust"
  fi
  rm -f "${tmp_pem}"
}

if security find-identity -p codesigning "${KEYCHAIN}" 2>/dev/null | grep -Fq "\"${CERT_NAME}\""; then
  echo "Code signing identity '${CERT_NAME}' already exists in ${KEYCHAIN}."
  trust_existing_cert
  security find-identity -v -p codesigning "${KEYCHAIN}" | grep -F "\"${CERT_NAME}\"" || true
  exit 0
fi

OPENSSL_BIN="/usr/bin/openssl"
if [[ ! -x "${OPENSSL_BIN}" ]]; then
  OPENSSL_BIN="$(command -v openssl)"
fi

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "${TMP_DIR}"' EXIT

cat > "${TMP_DIR}/codesign.cnf" << EOF
[ req ]
default_bits       = 2048
distinguished_name = req_dn
x509_extensions    = codesign_ext
prompt             = no

[ req_dn ]
CN = ${CERT_NAME}
O  = Omni-UI-Pilot Local Dev

[ codesign_ext ]
basicConstraints       = critical, CA:FALSE
keyUsage               = critical, digitalSignature
extendedKeyUsage       = critical, codeSigning
subjectKeyIdentifier   = hash
EOF

"${OPENSSL_BIN}" req -x509 -newkey rsa:2048 -nodes -days 3650 \
  -keyout "${TMP_DIR}/key.pem" \
  -out "${TMP_DIR}/cert.pem" \
  -config "${TMP_DIR}/codesign.cnf" >/dev/null 2>&1

P12_PASS="$(LC_ALL=C tr -dc 'A-Za-z0-9' </dev/urandom | head -c 24 || echo 'OmniLocalSign2026')"

# Prefer legacy/3DES-SHA1 PBE when using OpenSSL 3/4 so macOS `security import` always accepts the .p12
if "${OPENSSL_BIN}" version 2>/dev/null | grep -qE '^OpenSSL [34]\.'; then
  "${OPENSSL_BIN}" pkcs12 -export -legacy \
    -inkey "${TMP_DIR}/key.pem" \
    -in "${TMP_DIR}/cert.pem" \
    -out "${TMP_DIR}/identity.p12" \
    -name "${CERT_NAME}" \
    -passout "pass:${P12_PASS}"
else
  "${OPENSSL_BIN}" pkcs12 -export \
    -inkey "${TMP_DIR}/key.pem" \
    -in "${TMP_DIR}/cert.pem" \
    -out "${TMP_DIR}/identity.p12" \
    -name "${CERT_NAME}" \
    -passout "pass:${P12_PASS}"
fi

security import "${TMP_DIR}/identity.p12" \
  -k "${KEYCHAIN}" \
  -P "${P12_PASS}" \
  -T /usr/bin/codesign \
  -T /usr/bin/security >/dev/null

echo "Imported persistent local code-signing identity '${CERT_NAME}' into ${KEYCHAIN}:"
trust_existing_cert
security find-identity -v -p codesigning "${KEYCHAIN}" | grep -F "\"${CERT_NAME}\"" || true
