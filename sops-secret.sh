#!/usr/bin/env bash
#
# sops-secret.sh — Creates or edits Kubernetes Secrets encrypted with SOPS + age.
#
# Every Secret is one file: secrets/<namespace>/<name>.yaml (the folder is always the Secret's
# metadata.namespace). .sops.yaml encrypts only data/stringData.
#
# Examples:
#   ./sops-secret.sh -n blog-db -N blog -l DB_USER=bloguser -l DB_PASSWORD="$(openssl rand -hex 32)"
#   ./sops-secret.sh -n app-env -N blog --env-file ./app.env
#   ./sops-secret.sh -n tls-cert -N blog -t tls -f tls.crt=./cert.pem -f tls.key=./key.pem
#   ./sops-secret.sh -n registry-pull -N blog -t docker-registry -f config.json=./config.json
#   ./sops-secret.sh -n blog-db -N blog -l DB_PASSWORD=new --edit   # change one key, never decrypted on disk
#   ./sops-secret.sh -n blog-db -N blog --edit                      # open it in $EDITOR (sops edit)

set -euo pipefail

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
CYAN='\033[0;36m'
BOLD='\033[1m'
RESET='\033[0m'

SECRET_NAME=""
NAMESPACE=""
OUTPUT_DIR="secrets"
LITERALS=()
FILES=()
ENV_FILE=""
EDIT_MODE=false
DRY_RUN=false
SECRET_TYPE="generic"

usage() {
    cat <<EOF
${BOLD}sops-secret.sh${RESET} — Create or edit Kubernetes Secrets encrypted with SOPS + age

${BOLD}Use:${RESET}
  ./sops-secret.sh -n NAME -N NAMESPACE [options]

${BOLD}Options:${RESET}
  -n, --name NAME           Secret name (required)
  -N, --namespace NS        Secret namespace (required)
  -o, --output-dir DIR      Base directory (default: secrets). File: DIR/<namespace>/<name>.yaml
  -l, --literal KEY=VALUE   Literal value (repeatable)
  -f, --file KEY=PATH       File as value (repeatable)
  -e, --env-file PATH       .env file with KEY=VALUE lines
  -t, --type TYPE           generic (default), tls or docker-registry
  -E, --edit                Edit an existing secret: with -l, set those keys; without, open sops edit
  -d, --dry-run             Print the Secret IN PLAIN TEXT without saving it (never paste the output)
  -h, --help                Show this help

${BOLD}Tip:${RESET} values passed with -l end up in your shell history. For real secrets prefer
\$(openssl rand ...) or a temporary --env-file that you delete afterwards.
EOF
    exit 0
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        -n|--name)       SECRET_NAME="$2"; shift 2 ;;
        -N|--namespace)  NAMESPACE="$2"; shift 2 ;;
        -o|--output-dir) OUTPUT_DIR="$2"; shift 2 ;;
        -l|--literal)    LITERALS+=("$2"); shift 2 ;;
        -f|--file)       FILES+=("$2"); shift 2 ;;
        -e|--env-file)   ENV_FILE="$2"; shift 2 ;;
        -t|--type)       SECRET_TYPE="$2"; shift 2 ;;
        -E|--edit)       EDIT_MODE=true; shift ;;
        -d|--dry-run)    DRY_RUN=true; shift ;;
        -h|--help)       usage ;;
        *)
            echo -e "${RED}✗ Unknown option: $1${RESET}"
            echo "  Use -h or --help to see help"
            exit 1
            ;;
    esac
done

# ── Validations ─────────────────────────────────────────────────────────────
if [[ -z "$SECRET_NAME" || -z "$NAMESPACE" ]]; then
    echo -e "${RED}✗ Error: --name and --namespace are required${RESET}"
    exit 1
fi

OUTPUT_FILE="$OUTPUT_DIR/$NAMESPACE/$SECRET_NAME.yaml"

check_cmd() {
    if ! command -v "$1" &>/dev/null; then
        echo -e "${RED}✗ '$1' is not installed${RESET}"
        exit 1
    fi
}
check_cmd sops


if [[ ! -f ".sops.yaml" ]]; then
    echo -e "${RED}✗ .sops.yaml not found in the current directory. Run ./setup-sops.sh first.${RESET}"
    exit 1
fi

# ── Edit mode ───────────────────────────────────────────────────────────────
# The file is never decrypted in place: a plain-text Secret in the working tree ends up in a commit.
if $EDIT_MODE; then
    if [[ ! -f "$OUTPUT_FILE" ]]; then
        echo -e "${RED}✗ Secret to edit does not exist: $OUTPUT_FILE${RESET}"
        exit 1
    fi
    if [[ ${#FILES[@]} -gt 0 || -n "$ENV_FILE" ]]; then
        echo -e "${RED}✗ In --edit mode only -l is supported. For files, use --edit without -l or recreate the secret.${RESET}"
        exit 1
    fi
    if ((${#LITERALS[@]} == 0)); then
        # sops edit decrypts to a temporary file outside the repository and re-encrypts on save.
        exec sops edit "$OUTPUT_FILE"
    fi
    for lit in "${LITERALS[@]}"; do
        KEY="${lit%%=*}"
        VALUE="${lit#*=}"
        # The Secret stores "data" (base64). The value goes through stdin so it never shows in `ps`.
        printf '"%s"' "$(printf '%s' "$VALUE" | base64 | tr -d '\n')" \
            | sops set --value-stdin "$OUTPUT_FILE" "[\"data\"][\"$KEY\"]"
        echo -e "${GREEN}✓ $KEY updated in $OUTPUT_FILE${RESET}"
    done
    exit 0
fi

if [[ ${#LITERALS[@]} -eq 0 && ${#FILES[@]} -eq 0 && -z "$ENV_FILE" ]]; then
    echo -e "${RED}✗ Provide at least one literal (-l), file (-f) or env file (-e)${RESET}"
    exit 1
fi

# ── Build the Secret (local only, nothing touches the cluster) ──────────────
TMP_DIR=$(mktemp -d)
trap 'rm -rf "$TMP_DIR"' EXIT
TMP_SECRET="$TMP_DIR/secret.yaml"

case "$SECRET_TYPE" in
    generic) K8S_TYPE="Opaque" ;;
    tls) K8S_TYPE="kubernetes.io/tls" ;;
    docker-registry)
        if [[ ${#FILES[@]} -ne 1 || ${#LITERALS[@]} -gt 0 || -n "$ENV_FILE" ]]; then
            echo -e "${RED}✗ docker-registry requires exactly one file (-f config.json=PATH) and nothing else${RESET}"
            exit 1
        fi
        K8S_TYPE="kubernetes.io/dockerconfigjson"
        FILES=(".dockerconfigjson=${FILES[0]#*=}")
        ;;
    *)
        echo -e "${RED}✗ Unsupported secret type: $SECRET_TYPE${RESET}"
        exit 1
        ;;
esac

# Each entry becomes "  KEY: <base64>" under data. Values are base64-encoded, so any character is safe.
DATA_LINES=()
add_entry() {
    local key="$1" b64="$2"
    if [[ ! "$key" =~ ^[-._a-zA-Z0-9]+$ ]]; then
        echo -e "${RED}✗ Invalid key: '$key' (allowed: letters, digits, '-', '_', '.')${RESET}"
        exit 1
    fi
    DATA_LINES+=("  $key: $b64")
}

for lit in "${LITERALS[@]+"${LITERALS[@]}"}"; do
    [[ "$lit" == *=* ]] || { echo -e "${RED}✗ Literal must be KEY=VALUE: $lit${RESET}"; exit 1; }
    add_entry "${lit%%=*}" "$(printf '%s' "${lit#*=}" | base64 | tr -d '\n')"
done

for f in "${FILES[@]+"${FILES[@]}"}"; do
    [[ "$f" == *=* ]] || { echo -e "${RED}✗ File must be KEY=PATH: $f${RESET}"; exit 1; }
    FILE_PATH="${f#*=}"
    [[ -f "$FILE_PATH" ]] || { echo -e "${RED}✗ File not found: $FILE_PATH${RESET}"; exit 1; }
    add_entry "${f%%=*}" "$(base64 < "$FILE_PATH" | tr -d '\n')"
done

if [[ -n "$ENV_FILE" ]]; then
    [[ -f "$ENV_FILE" ]] || { echo -e "${RED}✗ Env file not found: $ENV_FILE${RESET}"; exit 1; }
    # Same rules as `kubectl create secret --from-env-file`: KEY=VALUE per line, '#' comments and
    # blank lines ignored, the value is taken literally (quotes are NOT removed).
    while IFS= read -r line || [[ -n "$line" ]]; do
        [[ -z "${line//[[:space:]]/}" || "$line" =~ ^[[:space:]]*# ]] && continue
        [[ "$line" == *=* ]] || { echo -e "${RED}✗ Invalid line in $ENV_FILE (expected KEY=VALUE)${RESET}"; exit 1; }
        add_entry "${line%%=*}" "$(printf '%s' "${line#*=}" | base64 | tr -d '\n')"
    done < "$ENV_FILE"
fi

(
    umask 077
    {
        echo "apiVersion: v1"
        echo "kind: Secret"
        echo "metadata:"
        echo "  name: $SECRET_NAME"
        echo "  namespace: $NAMESPACE"
        echo "type: $K8S_TYPE"
        echo "data:"
        printf '%s\n' "${DATA_LINES[@]}"
    } > "$TMP_SECRET"
)

if $DRY_RUN; then
    echo -e "${YELLOW}⚠ Plain-text Secret. Do NOT commit or paste this output anywhere:${RESET}"
    cat "$TMP_SECRET"
    exit 0
fi

# ── Encrypt ─────────────────────────────────────────────────────────────────
# Encrypt while the file is still in the temporary directory, then move the encrypted result.
# --filename-override makes sops pick the creation rule of the final path (secrets/...).
mkdir -p "$(dirname "$OUTPUT_FILE")"
sops --encrypt --filename-override "$OUTPUT_FILE" --input-type yaml --output-type yaml \
    "$TMP_SECRET" > "$TMP_DIR/encrypted.yaml"
mv "$TMP_DIR/encrypted.yaml" "$OUTPUT_FILE"

echo -e "${GREEN}✓ Encrypted Secret written to ${BOLD}$OUTPUT_FILE${RESET}"
echo -e "${CYAN}  Name:${RESET} $SECRET_NAME  ${CYAN}Namespace:${RESET} $NAMESPACE  ${CYAN}Type:${RESET} $SECRET_TYPE"
echo -e "${YELLOW}💡 Next:${RESET} reference it from the kustomization.yaml of its layer and commit both together"
echo "   (a referenced file that does not exist breaks the whole layer)."
