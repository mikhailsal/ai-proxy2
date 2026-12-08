# How to set up and rotate Vertex credentials with Workload Identity Federation

Use the backend's X.509 client certificate to obtain short-lived Google credentials for a dedicated Vertex service account. Use [the rotation procedure](#rotate-the-client-certificate) for an existing dedicated provider configured as described here.

## Prerequisites

- A Google Cloud project with billing enabled and permission to enable APIs, manage IAM and create a Workload Identity Federation pool.
- `gcloud` 538 or newer, OpenSSL 3, Python 3.8 or newer and `jq` on the operator machine. The backend image needs the Vertex adapter and `google-auth` 2.39 or newer with working X.509 support. The ADC refresh below checks the installed image before it replaces the running backend. [Google Cloud requirements](https://docs.cloud.google.com/iam/docs/workload-identity-federation-with-x509-certificates)
- The project's SSH and LXD settings in the local, gitignored `deploy.env`. The backend needs outbound access to Google STS, IAM Credentials and Vertex AI. [Repository deployment instructions](../README.md#-deployment)

## Prepare a certificate

Start a fresh Bash session from the repository checkout for each setup or rotation. Set `PROJECT_ID` to the project that should receive Vertex usage. Keep the session open until verification is complete. The scratch directory holds the private keys and is removed when the session exits.

```bash
set -euo pipefail
umask 077
PROJECT_ID='your-google-cloud-project'
PROJECT_NUMBER=$(gcloud projects describe "$PROJECT_ID" --format='value(projectNumber)')
ROLE_ID=aiProxyVertexPredict
ACCOUNT_ID=ai-proxy2-vertex
POOL_ID=ai-proxy2-prod
PROVIDER_ID=server-x509
SUBJECT=ai-proxy2-prod
ACCOUNT="$ACCOUNT_ID@$PROJECT_ID.iam.gserviceaccount.com"
POOL="projects/$PROJECT_NUMBER/locations/global/workloadIdentityPools/$POOL_ID"
WIF_DIR=$(mktemp -d)
trap 'rm -r -- "$WIF_DIR"' EXIT

openssl req -new -x509 -newkey rsa:3072 -noenc -sha256 -days 400 \
  -subj '/CN=ai-proxy2-prod WIF CA' -keyout "$WIF_DIR/ca.key" -out "$WIF_DIR/ca.pem" \
  -addext 'basicConstraints=critical,CA:TRUE,pathlen:0' \
  -addext 'keyUsage=critical,keyCertSign,cRLSign'
openssl req -new -newkey rsa:3072 -noenc -subj "/CN=$SUBJECT" \
  -keyout "$WIF_DIR/client.key" -out "$WIF_DIR/client.csr"
cat > "$WIF_DIR/client.ext" <<'EOF'
basicConstraints = critical, CA:FALSE
keyUsage = critical, digitalSignature, keyEncipherment
extendedKeyUsage = clientAuth
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid,issuer
EOF
openssl x509 -req -in "$WIF_DIR/client.csr" -CA "$WIF_DIR/ca.pem" \
  -CAkey "$WIF_DIR/ca.key" -CAcreateserial -days 365 -sha256 \
  -extfile "$WIF_DIR/client.ext" -out "$WIF_DIR/client.pem"
openssl verify -purpose sslclient -CAfile "$WIF_DIR/ca.pem" "$WIF_DIR/client.pem"
openssl x509 -in "$WIF_DIR/client.pem" -noout -enddate

write_trust_store() {
  python3 - "$WIF_DIR/trust-store.yaml" "$@" <<'PY'
import json
from pathlib import Path
import sys

anchors = dict.fromkeys(Path(path).read_text().strip() for path in sys.argv[2:])
Path(sys.argv[1]).write_text(
    "trustStore:\n  trustAnchors:\n"
    + "".join(f"  - pemCertificate: {json.dumps(pem)}\n" for pem in anchors)
)
PY
}
write_trust_store "$WIF_DIR/ca.pem"
set +e
```

Record the certificate expiry and schedule rotation before that date. If preparation exits on an error, resolve the error and restart in a fresh Bash session.

## Create the Google Cloud resources once

The project role grants only prediction. The provider accepts certificates for one subject, and the service account binding allows that subject to obtain a one-hour token. Keep this provider alone in its pool because the binding identifies the subject at pool scope. [Vertex AI permissions](https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/access-control), [Google Cloud federation guidance](https://docs.cloud.google.com/iam/docs/best-practices-for-using-workload-identity-federation#use_a_single_provider_per_workload_identity_pool_to_avoid_subject_collisions)

```bash
(
set -e
gcloud services enable iam.googleapis.com cloudresourcemanager.googleapis.com aiplatform.googleapis.com \
  sts.googleapis.com iamcredentials.googleapis.com --project "$PROJECT_ID"
gcloud iam roles create "$ROLE_ID" --project "$PROJECT_ID" \
  --title 'AI Proxy Vertex prediction' --permissions aiplatform.endpoints.predict --stage GA
gcloud iam service-accounts create "$ACCOUNT_ID" --project "$PROJECT_ID" \
  --display-name 'AI Proxy production Vertex ADC'
gcloud projects add-iam-policy-binding "$PROJECT_ID" \
  --member "serviceAccount:$ACCOUNT" --role "projects/$PROJECT_ID/roles/$ROLE_ID" \
  --condition=None --format=none
gcloud iam workload-identity-pools create "$POOL_ID" --project "$PROJECT_ID" \
  --location global --display-name 'AI Proxy production'
gcloud iam workload-identity-pools providers create-x509 "$PROVIDER_ID" \
  --project "$PROJECT_ID" --location global --workload-identity-pool "$POOL_ID" \
  --display-name 'AI Proxy server certificate' --trust-store-config-path "$WIF_DIR/trust-store.yaml" \
  --attribute-mapping 'google.subject=assertion.subject.dn.cn' \
  --attribute-condition "assertion.subject.dn.cn == '$SUBJECT'"
gcloud iam service-accounts add-iam-policy-binding "$ACCOUNT" --project "$PROJECT_ID" \
  --member "principal://iam.googleapis.com/$POOL/subject/$SUBJECT" \
  --role roles/iam.workloadIdentityUser --format=none
)
```

If a setup command fails, verify any existing role, service account, pool, provider and bindings against the values above, then run the missing steps in the same session. If the provider was created but the scratch directory is gone, use the rotation procedure to add a replacement CA before installing new credentials.

## Generate ADC and install the runtime files

Generate the credential configuration using the container's paths. Transfer only the four runtime files. The CA signing key stays in scratch and is removed when the operator shell exits.

```bash
(
set -euo pipefail
mkdir -p "$WIF_DIR/runtime"
install -m 600 "$WIF_DIR/client.pem" "$WIF_DIR/client.key" "$WIF_DIR/runtime/"
gcloud iam workload-identity-pools create-cred-config "$POOL/providers/$PROVIDER_ID" \
  --service-account "$ACCOUNT" --service-account-token-lifetime-seconds 3600 \
  --credential-cert-path /run/vertex-wif/client.pem \
  --credential-cert-private-key-path /run/vertex-wif/client.key \
  --credential-cert-configuration-output-file "$WIF_DIR/runtime/certificate.json" \
  --output-file "$WIF_DIR/adc-local-path.json"
jq '.credential_source.certificate |=
    (del(.use_default_certificate_config) | .certificate_config_location = "/run/vertex-wif/certificate.json")' \
  "$WIF_DIR/adc-local-path.json" > "$WIF_DIR/runtime/vertex-adc.json"

source ./deploy.env
VERTEX_CRED_DIR=${VERTEX_CRED_DIR:-/var/lib/ai-proxy2/vertex-wif}
install_credentials=$(cat <<'SH'
set -euo pipefail
umask 077
target=$1
mkdir -p -- "$(dirname -- "$target")"
staging=$(mktemp -d -- "$target.XXXXXXXX")
trap 'rm -r -- "$staging"' EXIT
tar -C "$staging" --no-same-owner -xf -
files=("$staging"/{client.pem,client.key,certificate.json,vertex-adc.json})
for file in "${files[@]}"; do test -s "$file"; done
chown 9999:9999 "$staging" "${files[@]}"
chmod 0400 "${files[@]}"
mv -T --no-clobber -- "$staging" "$target"
test ! -d "$staging"
trap - EXIT
SH
)
remote=$(python3 - "$DEPLOY_LXD_CONTAINER" "$install_credentials" "$VERTEX_CRED_DIR" <<'PY'
import shlex
import sys

container, script, target = sys.argv[1:]
print(shlex.join(["sudo", "-n", "lxc", "exec", container, "--", "bash", "-c", script, "_", target]))
PY
)
tar -C "$WIF_DIR/runtime" -cf - client.pem client.key certificate.json vertex-adc.json |
  ssh -o BatchMode=yes "$DEPLOY_SSH_HOST" "$remote"
)
```

The transfer publishes the directory after all four files are installed. Choose a fresh directory for each rotation. This example uses the backend image's default UID and GID, `9999:9999`. Use the configured image user if the deployment overrides it.

In the app directory inside LXD, create the server-only `docker-compose.vertex.yml` file. Set the project ID to the same value as above.

```yaml
services:
  backend:
    environment:
      - GOOGLE_CLOUD_PROJECT=your-google-cloud-project
      - GOOGLE_APPLICATION_CREDENTIALS=/run/vertex-wif/vertex-adc.json
      - GOOGLE_API_CERTIFICATE_CONFIG=/run/vertex-wif/certificate.json
    volumes:
      - /var/lib/ai-proxy2/vertex-wif:/run/vertex-wif:ro
```

Append `docker-compose.vertex.yml` to the existing list in local `DEPLOY_COMPOSE_FILES`. Keep the runtime directory and Compose override on the server.

## Apply and verify separately from a code release

When the Vertex-enabled image is already installed, recreate only the backend. In the app directory inside LXD, copy the complete `DEPLOY_COMPOSE_FILES` assignment from the operator machine's `deploy.env` into the shell. The block uses the whitespace-separated files in order and requires the Vertex override last.

```bash
(
set -euo pipefail
compose_list=${DEPLOY_COMPOSE_FILES:?Set the full Compose file list from deploy.env}
read -r -a compose_files <<< "${compose_list//$'\n'/ }"
if (( ${#compose_files[@]} == 0 )) || [[ ${compose_files[-1]} != docker-compose.vertex.yml ]]; then
  printf '%s\n' 'The Compose file list must end with docker-compose.vertex.yml.' >&2
  exit 1
fi
compose=(docker compose)
for file in "${compose_files[@]}"; do
  compose+=(-f "$file")
done
verify_vertex_adc() {
  "${compose[@]}" "$@" python - <<'PY'
from hashlib import sha256
from importlib.metadata import version
from pathlib import Path
import google.auth
from google.auth.transport.requests import Request

credentials, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
credentials.refresh(Request())
print("Vertex ADC refresh passed with google-auth", version("google-auth"))
print("Client certificate SHA-256:", sha256(Path("/run/vertex-wif/client.pem").read_bytes()).hexdigest())
PY
}
"${compose[@]}" config --quiet
verify_vertex_adc run --rm --no-deps --pull never --label traefik.enable=false -T backend
"${compose[@]}" up -d --no-deps --no-build --force-recreate backend
verify_vertex_adc exec -T backend
)
```

To roll back the initial setup, recreate the backend with the previous Compose file list and remove the Vertex override from `DEPLOY_COMPOSE_FILES`.

From the operator machine, set the proxy's base URL and verify a live completion. Expect `{"status":"ok"}` from health and `vertex:google/gemini-3.5-flash-lite` from the completion.

```bash
(
set -euo pipefail
PROXY_URL='https://your-proxy-host'
curl -fsS "$PROXY_URL/health" | jq -er '.status | select(. == "ok")'
read -rs -p 'Registered proxy key: ' PROXY_KEY
printf '\n'
printf 'header = "Authorization: Bearer %s"\n' "$PROXY_KEY" |
  curl -fsS --config - -H 'Content-Type: application/json' \
    --data '{"model":"google/gemini-3.5-flash-lite","messages":[{"role":"user","content":"Reply with OK."}],"max_tokens":16}' \
    "$PROXY_URL/v1/chat/completions" |
  jq -er 'select(.choices | length > 0) | .ai_proxy_route | select(. == "vertex:google/gemini-3.5-flash-lite")'
)
```

- A 403 on `iam.serviceAccounts.getAccessToken` immediately after binding can mean IAM is still propagating. Check the subject binding and retry after a few minutes. [IAM propagation](https://docs.cloud.google.com/iam/docs/access-change-propagation)
- If the certificate or ADC file cannot be read, check the container paths, mount and numeric UID. Check the certificate dates with `openssl x509 -in client.pem -noout -dates`.
- If route metadata is disabled, send the same completion request and confirm the resolved provider and model in the request inspector.
- If the proxy returns 403 before contacting Google, check that the request uses a registered proxy key allowed to use the model.

## Rotate the client certificate

Repeat [certificate preparation](#prepare-a-certificate) with the same project, pool, provider and subject. This procedure assumes a dedicated provider whose trust anchors sign the client certificates directly. To keep the previous certificate usable during the switch, read the current provider's public trust anchors and add the new CA alongside them.

```bash
(
set -euo pipefail
gcloud iam workload-identity-pools providers describe "$PROVIDER_ID" \
  --project "$PROJECT_ID" --location global --workload-identity-pool "$POOL_ID" \
  --format=json > "$WIF_DIR/provider.json"
python3 - "$WIF_DIR" <<'PY'
import json
from pathlib import Path
import sys

root = Path(sys.argv[1])
trust_store = json.loads((root / "provider.json").read_text())["x509"]["trustStore"]
if trust_store.get("intermediateCas"):
    raise SystemExit("This procedure requires a dedicated provider without intermediate CAs")
for index, anchor in enumerate(trust_store["trustAnchors"]):
    (root / f"old-ca-{index}.pem").write_text(anchor["pemCertificate"])
PY
write_trust_store "$WIF_DIR"/old-ca-*.pem "$WIF_DIR/ca.pem"
gcloud iam workload-identity-pools providers update-x509 "$PROVIDER_ID" \
  --project "$PROJECT_ID" --location global --workload-identity-pool "$POOL_ID" \
  --trust-store-config-path "$WIF_DIR/trust-store.yaml"
)
```

Set `VERTEX_CRED_DIR` to a **new** server directory, then repeat the credential generation and transfer block. Point the Compose mount at the new directory, keeping `/run/vertex-wif` as the container path. Apply the override and verify the backend and completion as above. Compare the SHA-256 printed by the running backend with `openssl dgst -sha256 "$WIF_DIR/client.pem"` to confirm it is using the new certificate. You can restore the previous mount source while that certificate is unexpired and its CA remains trusted. After verification, run `write_trust_store "$WIF_DIR/ca.pem"` and repeat the `update-x509` command to retire the previous anchors. [Provider update command](https://docs.cloud.google.com/sdk/gcloud/reference/iam/workload-identity-pools/providers/update-x509)
