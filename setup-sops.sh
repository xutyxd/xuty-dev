#!/usr/bin/env bash
#
# setup-sops.sh — Generates the age key of the cluster and writes .sops.yaml with its public key.
# Use: ./setup-sops.sh
#
# - age.key is the PRIVATE key (decrypts). It is gitignored: never force it with `git add -f`.
#   Keep a copy somewhere safe (password manager): without it, the secrets in Git are unreadable.
# - .sops.yaml holds the PUBLIC key (encrypts) and is committed: anyone with the repository can
#   encrypt, only the holder of age.key can decrypt.

set -euo pipefail

KEY_FILE="age.key"

if [[ -f "$KEY_FILE" ]]; then
    echo "Key $KEY_FILE already exists: it will be reused."
else
    (umask 077 && age-keygen -o "$KEY_FILE")
fi

PUBLIC_KEY_AGE=$(grep "^# public key:" "$KEY_FILE" | awk '{print $4}')

cat > .sops.yaml <<EOF
# sops encrypts only data/stringData of the Kubernetes Secrets under secrets/, so the rest of the
# manifest (kind, name, namespace) stays readable in Git.
# After changing the key, re-encrypt the existing files with: sops updatekeys <file>
creation_rules:
  - path_regex: secrets/.*\.yaml$
    encrypted_regex: '^(data|stringData)$'
    age: ${PUBLIC_KEY_AGE}
EOF

echo "✓ .sops.yaml written with public key ${PUBLIC_KEY_AGE}"
echo "  Load ${KEY_FILE} into the cluster as the sops-age Secret (see README, \"Bootstrap Flux\")."
