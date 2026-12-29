# [xuty.dev](https://xuty.dev)

A personal homelab built on GitOps and Infrastructure as Code: a single k3s node fully managed by
FluxCD from this repository.

All traffic enters through a Cloudflare Tunnel, so no port is open on the router or the node. Secrets
are committed encrypted with SOPS + age. Identity and permissions are delegated to the
[Ory](https://www.ory.sh) suite: one source of truth for people and machines. The source of truth for
Git is a self-hosted [Forgejo](https://forgejo.org) running in the same cluster; GitHub is a public
mirror. Images are built in the cluster too, and stored in its own registry. It watches itself, and makes a
backup every night.

## Philosophy

GitOps, KRM-native:

- **Kubernetes Resource Model** as the only API: deployments, ingress, secrets, identities.
- **Declarative and versioned**: everything is YAML in Git. The cluster is never fixed by hand: with
  `prune: true`, manual state is lost or conflicts with Git.
- **Continuous reconciliation**: Flux watches Git and converges the cluster to it.
- **Native RBAC, one identity provider**: no parallel access models. People and machines
  authenticate against Ory.
- **Zero public ports**: traffic only comes in through the outbound Cloudflare Tunnel.
- **Clean installs**: the repository holds everything needed to rebuild the node from scratch.

## Architecture

```
User ──HTTPS──> Cloudflare Edge ──> Cloudflare Tunnel (outbound from the cluster)
                                          │
                       ┌──────────────────┼──────────────────────────────┐
                       │ k3s              v                              │
                       │           cloudflared ──HTTP:80──> Traefik      │
                       │                                      │          │
                       │          ┌───────────────┬───────────┴───┐      │
                       │          v               v               v      │
                       │     apps (site)    Kratos / Hydra   (Oathkeeper │
                       │                    api-auth / oauth  ForwardAuth│
                       │                          │           for        │
                       │                          v           protected  │
                       │                     PostgreSQL       services)  │
                       │                                                 │
                       │   Flux CD <── Forgejo (git.<domain>) ──> GitHub │
                       │               source of truth     public mirror │
                       └─────────────────────────────────────────────────┘
```

## Repository layout

```
bootstrap/
  k3s/config.yaml            k3s server configuration (copied to the node before installing k3s)
  flux-system/
    gotk-components.yaml     Flux controllers (flux install --export)
    gotk-sync.yaml           Git source + root Kustomization (./clusters/homelab)
clusters/homelab/
  kustomization.yaml         What the root Kustomization applies, Flux itself included
  cluster-settings.yaml      Values of this cluster (its domains), read by every layer
  <layer>.yaml               One Flux Kustomization per layer: dependsOn, SOPS decryption, substitutions
prerequisites/               Secrets other layers read with postBuild.substituteFrom (ory-credentials)
database/                    Shared PostgreSQL (static PV)
identity/                    Ory suite with HelmReleases: kratos, hydra (+maester), keto (OPL), oathkeeper (+maester). And bia, their UI
access/                      Resources that USE Ory: clients/ (Hydra OAuth2Clients) and one folder per protected
                             service with its Oathkeeper Rules and Keto permissions (registry/)
infrastructure/              Platform services: cloudflared, coredns, forgejo (Git server + bootstrap CronJob),
                             registry, buildkit, forgejo-runner, image-automation, block-io, traefik (settings only)
backup/                      Nightly backups, weekly restore test and the restore job
observability/               Metrics, logs, dashboards and alerts: VictoriaMetrics, VictoriaLogs, Grafana, Alertmanager
apps/                        base/ (generic Deployment/Service/Ingress) + one folder per app
actions/                     Steps shared by the pipelines of every repository (Forgejo Actions)
secrets/<namespace>/         Kubernetes Secrets encrypted with SOPS (one file per Secret)
*.sh                         install-sops.sh, setup-sops.sh, sops-secret.sh
```

A resource that is not listed in its `kustomization.yaml` is not deployed. A `kustomization.yaml` that
lists a file that does not exist breaks its whole layer: commit Secrets together with the manifests
that use them.

### Flux layers and why they are separated

```
prerequisites ──> database ──> identity ──> access
prerequisites ──> backup
infrastructure ──> apps
observability
```

- **`dependsOn` and `healthChecks` only work between Flux Kustomizations.** Inside one Kustomization
  everything is applied at once. Ory must wait for a healthy Postgres before running its migrations,
  so Postgres and Ory are two chained Kustomizations.
- **Blast radius.** If Ory fails (Helm migrations, timeouts), only `identity` is not-Ready. The tunnel
  and the website keep reconciling.
- **`postBuild` applies to a whole Kustomization.** Only the layers that need the database passwords
  receive them.
- **CRDs installed by a HelmRelease.** `access` holds Oathkeeper `Rule` resources, whose CRD is
  installed by the identity HelmReleases: in the same Kustomization the dry-run would fail.
- **Independent lifecycles.** Rebuilding Ory never drags Postgres or the tunnel with it.
- **`observability` waits for nobody**: it is what tells you that the others fail.

### Values of the cluster in one place

`clusters/homelab/cluster-settings.yaml` holds the two domains. Every layer reads them with
`postBuild.substituteFrom`, so manifests use the variables (`git.${BASE_DOMAIN}`, …). To install this
repository on other domains, that file is the only one to change.

| Variable | Here | What is there |
| --- | --- | --- |
| `BASE_DOMAIN` | `xuty.dev` | The homelab: website, `git`, `registry`, `grafana` |
| `LITLINE_DOMAIN` | `litline.dev` | The products of litline: its website (the domain itself), Bia and Ory (`auth`, `api-auth`, `oauth`), `vitral`, `surco`, and the ones to come |

- Bia, Kratos and Hydra go together: the session cookie and the passkeys belong to their domain. Changing it signs
  everybody out and invalidates every passkey and security key.
- Forgejo and Grafana do not need to be in that domain: they send the user to Hydra and then keep their own session.
- **A new variable goes in a commit of its own, before the manifests that use it.** Every layer starts at once with
  each commit, and one that reads the ConfigMap before it is updated fails until its next retry (10 minutes).
- **`oauth.<litline domain>` has to answer before Forgejo starts**: it reads the configuration of Hydra through that
  address, and without it its pod does not start. The tunnel, its routes and the DNS go first.

Only the `${VAR}` form is substituted. Shell scripts embedded in manifests must use `$VAR`, or carry
the annotation `kustomize.toolkit.fluxcd.io/substitute: disabled`.

## Stack

| Component | Version | Purpose |
| --- | --- | --- |
| k3s | v1.37.4+k3s1 | Lightweight Kubernetes. Bundles Traefik, CoreDNS, containerd, flannel. |
| Flux CD | v2.10.2 | GitOps controllers. |
| SOPS + age | sops 3.13 | Secrets encrypted in Git, decrypted by Flux in the cluster. |
| Traefik | bundled with k3s | Ingress controller (entrypoint `web`, HTTP: Cloudflare terminates TLS). |
| cloudflared | 2026.12.2 | Cloudflare Tunnel client, one Deployment per tunnel. |
| PostgreSQL | 17.12-alpine | Database of Ory. |
| Ory Kratos / Hydra / Keto / Oathkeeper | charts 0.64.0 (v26.2.0) | Identity, OAuth2/OIDC, permissions, access decisions. |
| Forgejo | 15.0.14 LTS (chart 17.3.5) | Git server, source of truth of this repository. SQLite. |
| Forgejo runner | 13.3.0 (Docker 29.10.2) | Runs the pipelines (Forgejo Actions). |
| BuildKit | v0.35.2 | Builds the images, amd64 and arm64 (QEMU). |
| Distribution | 3.1.5 | Container registry, access controlled by Ory. |
| [Block IO](https://git.xuty.dev/xuty-lab/block-io) | 1.0.0, updated by Flux | File storage that saves what is repeated only once. On trial. |
| restic | 0.20.0 | Backups: encrypted, deduplicated. |
| VictoriaMetrics + vmalert | v1.159.0 | Metrics (it collects them itself) and alert rules. |
| VictoriaLogs + vlagent | v1.56.0 | Logs of every container. |
| Alertmanager | v0.35.1 | Emails of the alerts. |
| Grafana | 13.4.1 | Dashboards, login through Ory. |
| node-exporter, kube-state-metrics, postgres-exporter | v1.13.1, v2.21.0, v0.21.1 | State of the node, of Kubernetes and Flux, of Postgres. |

Images and charts are always pinned to an exact version, never `latest`.

## Installation

Requirements: a server with Ubuntu Server (tested on 26.04, x86_64) with free space in its LVM volume
group, a domain managed by Cloudflare and a Cloudflare account.

### 1. Prepare the node

Disable swap (the kubelet requires it):

```bash
sudo swapoff -a
sudo sed -i '/\sswap\s/ s/^/#/' /etc/fstab
```

Every service with its own data gets its own logical volume mounted at `/srv/<service>`, so each one
can be sized, monitored and grown on its own. For the database:

```bash
sudo lvcreate -L 20G -n database ubuntu-vg
sudo mkfs.ext4 /dev/ubuntu-vg/database
sudo mkdir -p /srv/database
echo "UUID=$(sudo blkid -s UUID -o value /dev/ubuntu-vg/database)  /srv/database  ext4  defaults,noatime,discard  0  2" | sudo tee -a /etc/fstab
sudo systemctl daemon-reload && sudo mount -a

# Data folder, owned by the "postgres" user of the alpine image (UID/GID 70)
sudo mkdir -p /srv/database/postgres && sudo chown 70:70 /srv/database/postgres
```

Same steps for Forgejo, with a 50G volume at `/srv/forgejo` and its data folder owned by the user of
the rootless image (UID/GID 1000): `sudo mkdir -p /srv/forgejo/data && sudo chown 1000:1000 /srv/forgejo/data`.
For the registry, 50G at `/srv/registry`, with `/srv/registry/data` also owned by 1000:1000. And for
observability, 50G at `/srv/observability` with one folder per service (Grafana runs as 472):

```bash
sudo mkdir -p /srv/observability/metrics /srv/observability/logs /srv/observability/grafana
sudo chown 1000:1000 /srv/observability/metrics /srv/observability/logs
sudo chown 472:472 /srv/observability/grafana
```

For Block IO, two volumes: 100G for the data and 10G for the index, which has to stay on the SSD.

```bash
for VOLUME in block-io:100G block-io-index:10G; do
  NAME="${VOLUME%:*}"
  sudo lvcreate -L "${VOLUME#*:}" -n "$NAME" ubuntu-vg
  sudo mkfs.ext4 "/dev/ubuntu-vg/$NAME"
  sudo mkdir -p "/srv/$NAME"
  echo "UUID=$(sudo blkid -s UUID -o value "/dev/ubuntu-vg/$NAME")  /srv/$NAME  ext4  defaults,noatime,discard  0  2" | sudo tee -a /etc/fstab
done
sudo systemctl daemon-reload && sudo mount -a
# Only with both mounted: on an unmounted folder the data would end up in the disk of the system
mountpoint /srv/block-io && mountpoint /srv/block-io-index &&
  sudo mkdir /srv/block-io/data /srv/block-io-index/data &&
  sudo chown 1000:1000 /srv/block-io/data /srv/block-io-index/data
```

The backups go to another disk, a USB one here, so that they survive the disk of the node. `mkfs.ext4` erases
it: check the device with `lsblk` first, and **skip it if the disk already holds backups**, mount it only.

```bash
DISK=/dev/sdX
sudo parted -s "$DISK" mklabel gpt mkpart backup ext4 1MiB 100%
sudo mkfs.ext4 -L backup -m 0 -T largefile "${DISK}1"
sudo mkdir -p /srv/backup
# nofail: the node also starts without the disk
echo "UUID=$(sudo blkid -s UUID -o value "${DISK}1")  /srv/backup  ext4  defaults,noatime,nofail,x-systemd.device-timeout=10s  0  2" | sudo tee -a /etc/fstab
sudo systemctl daemon-reload && sudo mount /srv/backup
sudo mkdir -p /srv/backup/restic /srv/backup/keys
sudo chown 1000:1000 /srv/backup/restic /srv/backup/keys && sudo chmod 700 /srv/backup/restic /srv/backup/keys
```

To grow a volume later: `sudo lvextend -L +10G /dev/ubuntu-vg/database && sudo resize2fs /dev/ubuntu-vg/database`.

### 2. Install k3s

```bash
sudo mkdir -p /etc/rancher/k3s
sudo cp bootstrap/k3s/config.yaml /etc/rancher/k3s/config.yaml
curl -sfL https://get.k3s.io | INSTALL_K3S_VERSION=v1.37.4+k3s1 sh -s - server

# kubeconfig for the current user
mkdir -p ~/.kube
sudo cp /etc/rancher/k3s/k3s.yaml ~/.kube/config
sudo chown "$USER:$USER" ~/.kube/config
chmod 600 ~/.kube/config

# The kubectl bundled with k3s reads /etc/rancher/k3s/k3s.yaml (root only) unless KUBECONFIG is set
echo 'export KUBECONFIG=$HOME/.kube/config' >> ~/.bashrc
```

> **Ubuntu 26.04 and AppArmor: use k3s v1.37.4+k3s1 or newer, and reboot after replacing an older
> k3s.** Since kernel 7.0.0-4x, with `kernel.apparmor_restrict_unprivileged_unconfined=1` (the
> Ubuntu default), container processes run with the stacked label
> `cri-containerd.apparmor.d//&unconfined`. Older containerd profiles only allow signals to the plain
> label, so every signal inside a container is denied (`apparmor="DENIED" operation="signal"` in
> `journalctl -k`): Postgres cannot stop or checkpoint, tini cannot forward signals. The containerd
> v2.3.8 shipped with k3s v1.37.4 allows the stacked label.
>
> containerd does not load its profile when one with the same name is already loaded in the kernel,
> and `k3s-uninstall.sh` does not unload it. After replacing an older k3s, reboot the node so the new
> profile is the one loaded. Check with `sudo journalctl -k -b | grep -c 'operation="signal"'` (0).

### 3. Install the tools

```bash
# Flux CLI
curl -s https://fluxcd.io/install.sh | sudo bash

# SOPS and age (amd64 or arm64)
./install-sops.sh
```

### 4. Configure SOPS + age

```bash
./setup-sops.sh
```

It creates `age.key` (the **private** key, gitignored) and writes `.sops.yaml` with the **public** key.
Anyone can encrypt with the repository; only the holder of `age.key` can decrypt. Store a copy of
`age.key` in a password manager: without it, the secrets in Git and the [backups](#backups) are unreadable.

A second copy, protected with a passphrase, can live on the backup disk:

```bash
age -p age.key | ssh <user>@<node> 'umask 077; cat > /srv/backup/keys/age.key.age'
ssh <user>@<node> cat /srv/backup/keys/age.key.age | age -d | cmp - age.key && echo "The copy is good"
```

### 5. Create the secrets

One file per Secret at `secrets/<namespace>/<name>.yaml`, created with `sops-secret.sh`:

```bash
# Database passwords of Ory: ONE source, read by Postgres (roles) and Ory (DSNs) through postBuild
./sops-secret.sh -n ory-credentials -N flux-system \
  -l KRATOS_PASSWORD="$(openssl rand -hex 32)" \
  -l HYDRA_PASSWORD="$(openssl rand -hex 32)" \
  -l KETO_PASSWORD="$(openssl rand -hex 32)"

# Postgres superuser
./sops-secret.sh -n postgres-credentials -N database -l POSTGRES_PASSWORD="$(openssl rand -hex 32)"

# Hydra and Kratos system secrets (key names are the ones the charts expect;
# secretsCipher must be exactly 32 characters)
./sops-secret.sh -n hydra-credentials -N identity \
  -l secretsSystem="$(openssl rand -hex 32)" \
  -l secretsCookie="$(openssl rand -hex 32)"
./sops-secret.sh -n kratos-credentials -N identity \
  -l secretsDefault="$(openssl rand -hex 32)" \
  -l secretsCookie="$(openssl rand -hex 32)" \
  -l secretsCipher="$(openssl rand -hex 16)"

# Forgejo machine account (used by the bootstrap CronJob through the API; people never use it)
./sops-secret.sh -n forgejo-admin -N forgejo -l username=forgejo-admin -l password="$(openssl rand -hex 32)"

# OAuth2 client of Forgejo in Hydra: the SAME credentials in two Secrets, one read by hydra-maester
# (keys CLIENT_ID/CLIENT_SECRET) and one read by the Forgejo chart (keys key/secret)
CLIENT_SECRET="$(openssl rand -hex 32)"
./sops-secret.sh -n hydra-client-forgejo -N identity -l CLIENT_ID=forgejo -l CLIENT_SECRET="$CLIENT_SECRET"
./sops-secret.sh -n forgejo-oauth -N forgejo -l key=forgejo -l secret="$CLIENT_SECRET"
unset CLIENT_SECRET

# Machine user of Flux in Forgejo: the same password for the bootstrap CronJob and for Flux
PASSWORD="$(openssl rand -hex 32)"
./sops-secret.sh -n flux-bot -N forgejo     -l username=flux-bot -l password="$PASSWORD"
./sops-secret.sh -n flux-bot -N flux-system -l username=flux-bot -l password="$PASSWORD"
unset PASSWORD

# Role of Postgres that only reads statistics
./sops-secret.sh -n postgres-metrics -N database -l METRICS_PASSWORD="$(openssl rand -hex 32)"

# OAuth2 client of Grafana: like the one of Forgejo, the same credentials in two Secrets
CLIENT_SECRET="$(openssl rand -hex 32)"
./sops-secret.sh -n hydra-client-grafana -N identity -l CLIENT_ID=grafana -l CLIENT_SECRET="$CLIENT_SECRET"
./sops-secret.sh -n grafana-oauth -N observability -l client_id=grafana -l client_secret="$CLIENT_SECRET" \
  -l secret_key="$(openssl rand -hex 32)"
unset CLIENT_SECRET

# Password that encrypts the backups
./sops-secret.sh -n restic -N backup -l RESTIC_PASSWORD="$(openssl rand -hex 32)"

# Runner of Forgejo Actions: the same token on both sides (40 hexadecimal characters)
TOKEN="$(openssl rand -hex 20)"
./sops-secret.sh -n runner-token -N forgejo        -l token="$TOKEN"
./sops-secret.sh -n runner-token -N forgejo-runner -l token="$TOKEN"
# Its uuid, for infrastructure/forgejo-runner/config.yaml: the first 16 characters, an identifier
printf '%s' "${TOKEN:0:16}" | od -An -tx1 | tr -d ' \n' | sed -E 's/(.{8})(.{4})(.{4})(.{4})(.{12})/\1-\2-\3-\4-\5\n/'
unset TOKEN
```

Clients of the registry, one per actor (declared in `access/clients/registry.yaml`). Each one also has the
same credentials in two Secrets, one for Hydra and one for whoever uses them:

```bash
# Pipeline of a repository: ci-<repository>
for REPO in xuty.dev bia block-io vitral litline surco; do
  SECRET="$(openssl rand -hex 32)"
  ./sops-secret.sh -n "hydra-client-ci-$REPO" -N identity -l CLIENT_ID="ci-$REPO" -l CLIENT_SECRET="$SECRET"
  ./sops-secret.sh -n "actions-$REPO" -N forgejo -l REGISTRY_USERNAME="ci-$REPO" -l REGISTRY_PASSWORD="$SECRET"
done

# The pipelines of Vitral and Surco also sign their app for Android. The keys are not made here: phones only accept the
# one they know
for REPO in vitral surco; do
  SOPS_AGE_KEY_FILE="$PWD/age.key" ./sops-secret.sh -n "actions-$REPO" -N forgejo --edit \
    -l ANDROID_KEYSTORE="$(base64 -w0 ~/.config/$REPO/android.jks)" \
    -l ANDROID_KEYSTORE_PASSWORD="$(cat ~/.config/$REPO/android.pass)"
done

# Whoever pulls: <client> <namespace of its registry-pull Secret>
umask 077
while read -r CLIENT NAMESPACE; do
  SECRET="$(openssl rand -hex 32)"
  ./sops-secret.sh -n "hydra-client-$CLIENT" -N identity -l CLIENT_ID="$CLIENT" -l CLIENT_SECRET="$SECRET"
  printf '{"auths":{"registry.xuty.dev":{"auth":"%s"}}}' "$(printf '%s:%s' "$CLIENT" "$SECRET" | base64 -w0)" > /tmp/config.json
  ./sops-secret.sh -n registry-pull -N "$NAMESPACE" -t docker-registry -f config.json=/tmp/config.json
done <<'EOF'
pull-xuty-dev xuty-dev
pull-identity identity
pull-block-io block-io
pull-vitral vitral
pull-litline litline
pull-surco surco
pull-flux flux-system
EOF
shred -u /tmp/config.json; unset SECRET

# Vitral: its Hydra client, the token of Block IO and its password in Postgres, each one in two Secrets
SECRET="$(openssl rand -hex 32)"; TOKEN="$(openssl rand -hex 32)"; DATABASE="$(openssl rand -hex 32)"
./sops-secret.sh -n hydra-client-vitral -N identity -l CLIENT_ID=vitral -l CLIENT_SECRET="$SECRET"
./sops-secret.sh -n block-io-access -N block-io -l ACCESS_TOKEN="$TOKEN"
./sops-secret.sh -n vitral -N vitral -l OAUTH_CLIENT_SECRET="$SECRET" -l BLOCK_IO_TOKEN="$TOKEN" \
  -l DATABASE_PASSWORD="$DATABASE" -l TRANSFER_SECRET="$(openssl rand -hex 32)"
./sops-secret.sh -n postgres-vitral -N database -l VITRAL_PASSWORD="$DATABASE"
unset SECRET TOKEN DATABASE

# Surco: the Hydra client that people enter with, its service account in Vitral and its password in Postgres, each one
# in two Secrets
SECRET="$(openssl rand -hex 32)"; ACCOUNT="$(openssl rand -hex 32)"; DATABASE="$(openssl rand -hex 32)"
./sops-secret.sh -n hydra-client-surco -N identity -l CLIENT_ID=surco -l CLIENT_SECRET="$SECRET"
./sops-secret.sh -n hydra-client-surco-vitral -N identity -l CLIENT_ID=surco-vitral -l CLIENT_SECRET="$ACCOUNT"
./sops-secret.sh -n surco -N surco -l OAUTH_CLIENT_SECRET="$SECRET" -l VITRAL_CLIENT_SECRET="$ACCOUNT" \
  -l DATABASE_PASSWORD="$DATABASE"
./sops-secret.sh -n postgres-surco -N database -l SURCO_PASSWORD="$DATABASE"
unset SECRET ACCOUNT DATABASE
```

Secrets that come from an external service are better written to a temporary env file, so they do
not end up in the shell history:

```bash
# SMTP for Kratos (recovery and verification emails), e.g. Resend: smtps://resend:<api-key>@smtp.resend.com:465
# Cloudflare Tunnel tokens, one per domain (step 6)
umask 077
printf 'KRATOS_SMTP=%s\n' 'smtps://resend:re_...@smtp.resend.com:465' > /tmp/smtp.env
./sops-secret.sh -n kratos-smtp -N identity --env-file /tmp/smtp.env
# For the emails of the alerts, only the key. Here it is another one: each domain has its own account of Resend
printf 'password=%s\n' 're_...' > /tmp/alerts.env
./sops-secret.sh -n alertmanager-smtp -N observability --env-file /tmp/alerts.env
printf 'CLOUDFLARE_TOKEN=%s\n' 'eyJhIjoi...' > /tmp/tunnel.env
./sops-secret.sh -n cloudflared-credentials -N cloudflared --env-file /tmp/tunnel.env
printf 'CLOUDFLARE_TOKEN=%s\n' 'eyJhIjoi...' > /tmp/tunnel.env # the one of LITLINE_DOMAIN
./sops-secret.sh -n cloudflared-credentials-litline -N cloudflared --env-file /tmp/tunnel.env
shred -u /tmp/smtp.env /tmp/alerts.env /tmp/tunnel.env
```

Change a value later without ever writing the file in plain text:

```bash
./sops-secret.sh -n postgres-credentials -N database -l POSTGRES_PASSWORD="$(openssl rand -hex 32)" --edit
./sops-secret.sh -n postgres-credentials -N database --edit   # opens sops edit
```

Never run `sops --decrypt --in-place`: a plain-text Secret in the working tree ends up in a commit.
`--dry-run` prints the Secret in plain text: use it only to check, never paste its output.

### 6. Cloudflare Tunnels

In *Cloudflare Zero Trust → Networks → Tunnels → Create a tunnel (Cloudflared)*, create one per
domain and copy each token (`eyJhIjoi...`) into its Secret (step 5): `cloudflared-credentials` for `xuty.dev`,
`cloudflared-credentials-litline` for `litline.dev`.

The tunnels are remotely managed: their routes live in the Cloudflare dashboard, not in Git. Add these
*published applications*:

| Tunnel | Subdomain | Domain | Service URL |
| --- | --- | --- | --- |
| `xuty.dev` | (empty) | `xuty.dev` | `http://traefik.kube-system.svc.cluster.local:80` |
| `xuty.dev` | `*` | `xuty.dev` | `http://traefik.kube-system.svc.cluster.local:80` |
| `litline.dev` | (empty) | `litline.dev` | `http://traefik.kube-system.svc.cluster.local:80` |
| `litline.dev` | `*` | `litline.dev` | `http://traefik.kube-system.svc.cluster.local:80` |

The empty subdomain is the root domain (Cloudflare uses CNAME flattening); `*` covers every subdomain.
Check that the four DNS records exist and are proxied.
Each domain that sends emails has to be verified in the account of Resend its key belongs to: Bia sends from
`litline.dev` (`kratos-smtp`) and the alerts from `xuty.dev` (`alertmanager-smtp`), each one with its own account. The free plan only certifies one level of
subdomains: use flat names (`api-auth.litline.dev`, not `api.auth.litline.dev`).

### 7. Bootstrap Flux

Commit and push everything first, to GitHub too: Flux reads the repository, not your working tree.

```bash
# Flux controllers (CRDs + deployments)
kubectl apply -f bootstrap/flux-system/gotk-components.yaml
kubectl wait --for=condition=ready pod -l app.kubernetes.io/part-of=flux -n flux-system --timeout=180s

# Private age key, so Flux can decrypt the secrets
kubectl create secret generic sops-age --namespace=flux-system --from-file=age.agekey=age.key

# Git source + root Kustomization, pointing to GITHUB for this first sync (see below)
sed 's#url: http://forgejo-http.*#url: https://github.com/xutyxd/xuty-dev.git#' \
  bootstrap/flux-system/gotk-sync.yaml | kubectl apply -f -
```

The repository is public, so Flux needs no credentials to read it.

On a clean install Forgejo does not exist yet, so the first sync comes from the GitHub mirror. That
first revision already declares the Forgejo URL: Flux points itself to Forgejo, the fetch fails while
Forgejo is starting, and meanwhile Flux keeps applying the revision it already has, which deploys
Forgejo and its bootstrap CronJob. The CronJob seeds the repository from GitHub, the next fetch
succeeds and the cluster follows Forgejo from then on. Nothing to do by hand.

### 8. Verify

```bash
flux get kustomizations          # every layer Ready
flux get helmreleases -A         # kratos, hydra, keto, oathkeeper Ready
kubectl -n identity get pods
curl -s https://api-auth.litline.dev/health/ready     # Kratos
curl -s https://oauth.litline.dev/.well-known/openid-configuration | head -c 300   # Hydra
flux get sources git             # flux-system follows Forgejo (http://forgejo-http...)
kubectl -n forgejo logs job/$(kubectl -n forgejo get jobs -o name | tail -1 | cut -d/ -f2)  # bootstrap
```

## Identity (Ory)

| Component | Role | Exposure |
| --- | --- | --- |
| Kratos | Identities, login, registration, recovery, verification | `api-auth.<litline domain>` (public API only) |
| Hydra | OAuth2 / OpenID Connect provider | `oauth.<litline domain>` (public endpoint only) |
| Keto | Permissions (OPL model in `identity/keto/namespaces.keto.ts`) | Internal |
| Oathkeeper | Access decisions (Decision API, used by Traefik ForwardAuth) | Internal |
| [Bia](https://github.com/litline/bia) | Screens of Kratos and Hydra, account and administration panel (`/admin`) | `auth.<litline domain>` |

- The admin APIs of Kratos (4434) and Hydra (4445) are **never** exposed. NetworkPolicies limit which
  pod can reach which port.
- **Sign-in methods**: password, one-time code by email and passkeys; as second factor, security keys,
  authenticator app and backup codes. Whoever sets up a second factor must use it from then on.
- **Usernames are unique** whatever the sign-in method (Kratos rejects a duplicate on registration and
  on rename, ignoring case). It matters: administrators are declared by username.
- **Administrators of Bia** are declared in `identity/bia/admins/admins.json`. A CronJob (every 10
  minutes) writes them to Keto, and removes any direct member of the role that is not in the list.
- **Emails** live in `identity/kratos/courier`: one file per email with what it says, in Spanish and English, and
  three layouts for how it looks (subject, plain text, HTML), with the colors of
  [`@litline/design`](https://github.com/litline/design). They use the language of the screens: Bia starts each flow with
  `?lang=`. Kratos writes them while it answers the request, so a mistake in a template breaks that flow: try the
  change in a local Kratos before pushing it.
- **Protecting a service with Ory** (no auth in the service itself): Traefik asks Oathkeeper's Decision
  API (ForwardAuth) on every request. Hydra answers *who are you* (one OAuth2 client per actor,
  declared as an `OAuth2Client`), Keto answers *what can you do*. Oathkeeper's proxy (4455) is not used:
  it always strips the trailing slash of the path, which breaks services such as a Docker registry.
- **Oathkeeper is only Ready with at least one access rule** (`/health/ready` answers "No rules
  found." otherwise, and it cannot be disabled). `access/oathkeeper-sentinel-rule.yaml` keeps one
  deny-all rule on the reserved `sentinel.invalid` host: keep it even once real rules exist.
- The database passwords live only in `ory-credentials`. Git only contains templates with `${...}`.

> The Postgres image runs `database/configmap-initdb.yaml` only on its first start, with an empty data
> directory. A role or database added later needs a Job, like `database/vitral.yaml`
> and `database/surco.yaml`.

## Git (Forgejo)

Forgejo, at `git.<domain>`, is the source of truth: Flux reads this repository from it through the
internal Service (`http://forgejo-http.forgejo.svc.cluster.local:3000`, no Cloudflare, no token).

- **Login only through Ory.** Forgejo's authentication source `ory` is an OpenID Connect client of
  Hydra (`access/clients/forgejo.yaml`). Local sign-in and local registration are disabled. An
  account is created on the first Ory login, named after the Kratos trait
  `username`, which Bia sends in the `preferred_username` claim of the ID token.
- **New accounts are restricted**: they only see what they are given and cannot create repositories.
  Privileged users (administrator, unrestricted, owner of the organization) are declared in
  `infrastructure/forgejo/bootstrap/settings.json`.
- **Bootstrap CronJob** (every 10 minutes, idempotent): makes sure the organization `xuty-lab`
  exists, seeds missing repositories from their `seed` URL (this is how a clean install gets them
  back), loads the Actions secrets of each repository, creates the machine users and applies the
  privileges of the people that already logged in once.
- **Machine user `flux-bot`**: Flux commits new image tags with it (see [Images](#images)). It can only
  write in this repository.
- **Machine account `forgejo-admin`**: used by the CronJob through the API, and for emergencies. It
  cannot sign in to the web UI.
- **No SSH.** Git uses HTTPS with access tokens. Cloudflare's free plan rejects requests over 100 MB,
  so very large pushes through `git.<domain>` fail.

### Pushing

Sign in to `git.<domain>` through Ory and create a token with the scope `write:repository` (Settings →
Applications). When git asks for credentials: your username and, as password, the token.

If Ory does not work, push with a token of the machine account (the commit author is still you; the
token only authenticates the push), and delete it afterwards:

```bash
# Locally, from the root of the repository. sops does not look for age.key in the current folder.
export SOPS_AGE_KEY_FILE="$PWD/age.key"
# The token is the "sha1" field of the answer, shown only once: keep it in your password manager.
# When git asks for credentials: user forgejo-admin, password the token.
PASSWORD="$(sops -d --extract '["data"]["password"]' secrets/forgejo/forgejo-admin.yaml | base64 -d)"
curl -s -u "forgejo-admin:$PASSWORD" -H 'Content-Type: application/json' \
  -d '{"name":"emergency-push","scopes":["write:repository"]}' \
  https://git.xuty.dev/api/v1/users/forgejo-admin/tokens
unset PASSWORD
```

### Mirror to GitHub

Forgejo pushes every commit to the `mirror` URL of each repository in `settings.json` (push mirror
created by the bootstrap CronJob). Push only to Forgejo: the mirror overwrites whatever is on GitHub,
and **deletes the branches and tags that Forgejo does not have**. Versions are always created in Forgejo.
`"mirror": null` stops it and leaves GitHub as it is.

The token is a GitHub fine-grained token with access to the mirrored repositories of `xutyxd`, and the permissions
*Contents: read and write* and *Workflows: read and write* (without the second one, GitHub rejects any
commit that touches `.github/workflows`):

```bash
read -rsp 'GitHub token: ' PAT; echo
./sops-secret.sh -n github-mirror -N forgejo -l username=xutyxd -l token="$PAT"
unset PAT
```

A token only reaches one owner. Bia, Vitral, Surco, Block IO and the website of litline are in the organization `litline`, so they use
another one with the same permissions and *Resource owner* `litline`. The bootstrap looks for it in
`/secrets/mirrors/<owner>`, mounted in `cronjob.yaml`:

```bash
read -rsp 'GitHub token of litline: ' PAT; echo
./sops-secret.sh -n github-mirror-litline -N forgejo -l username=xutyxd -l token="$PAT"
unset PAT
```

The pipelines of Vitral and Surco get that same token as `GH_TOKEN`: the installers of their apps are in the releases of
GitHub, because the tunnel of Cloudflare is not to give out files.

When it expires, store the new one with the same command plus `--edit`, only with `-l token=`. The
next failed sync makes the CronJob recreate the mirror with the new token.

### When Forgejo is down

Flux keeps applying the last revision it fetched: the cluster keeps running, but a fix cannot reach
it through Forgejo. Push the fix to GitHub and point Flux there until Forgejo is back. Suspend the
root Kustomization first: it reconciles `gotk-sync.yaml` and would put the Forgejo URL back.

```bash
flux suspend kustomization flux-system
kubectl -n flux-system patch gitrepository flux-system --type merge \
  -p '{"spec":{"url":"https://github.com/xutyxd/xuty-dev.git"}}'
# ... the layers now follow GitHub. Once Forgejo is back and has the fix:
flux resume kustomization flux-system   # restores the Forgejo URL from Git
```

## Images

What is public goes to Docker Hub; what the cluster runs comes from its own registry,
`registry.<domain>`, private: every pull and push needs credentials.

```
push to main ──> Forgejo Actions ──> BuildKit ──> registry.<domain>/<name>:<version>
 (feat, fix)     (forgejo-runner)                           │
                 semantic-release: version, tag, release    │ scanned every minute
                                                            v
   deployed by Flux <── commit of flux-bot to main <── image automation
```

### Who can do what

The registry only stores. Traefik asks Oathkeeper on every request: Hydra checks the credentials (Basic
auth with the id and secret of an OAuth2 client) and Keto the permission on that repository.

| Where | What |
| --- | --- |
| `access/clients/registry.yaml` | The clients: `ci-<repository>` for pipelines, `pull-<namespace>` for whoever pulls |
| `access/registry/permissions/permissions.json` | What each client can do. Written to Keto by a CronJob every 10 minutes |
| `access/registry/rules.yaml` | Generic Oathkeeper rules: a new image does not touch them |

A role: `owners` pull, push and delete; `editors` pull and push; `viewers` only pull.

Inside the cluster `registry.<domain>` resolves to Traefik (`infrastructure/coredns`), so pushes and tag
scans never leave it. The node pulls through Cloudflare like any other client. From outside, a layer over
100 MB cannot be pushed (limit of Cloudflare's free plan); from a pipeline there is no limit.

### Pipelines

Forgejo Actions read `.forgejo/workflows` of each repository with `"actions": true` in `settings.json`.
Use `runs-on: docker`. Jobs are containers without privileges nor a Docker daemon: images are built in the
shared BuildKit, with the step of this repository:

```yaml
- uses: https://git.xuty.dev/xuty-lab/xuty-dev/actions/buildkit@main
  with:
    username: ${{ secrets.REGISTRY_USERNAME }}
    password: ${{ secrets.REGISTRY_PASSWORD }}
- run: buildx build --platform linux/amd64,linux/arm64 --tag registry.xuty.dev/<name>:<version> --push .
```

Jobs can reach the Internet, Forgejo and BuildKit; NetworkPolicies keep them away from the rest of the
cluster and the local network. Still, the Docker daemon of the runner and BuildKit are privileged
containers: only give write access to repositories with Actions to people you trust with the node.

### Automatic updates

An image follows its `ImagePolicy` (`infrastructure/image-automation/images.yaml`, stable versions only)
through a comment next to its tag, in the `kustomization.yaml` of the app:

```yaml
images:
  - name: bia # the "image" of the Deployment
    newName: registry.${BASE_DOMAIN}/bia
    newTag: 1.2.0 # {"$imagepolicy": "flux-system:bia:tag"}
```

Flux commits the new tag to `main`, so your clone falls behind: `git pull --rebase` before pushing. To go
back to a previous version, revert the commit and narrow the `range` of the policy (for example
`">=1.0.0 <1.3.0"`), or the next run updates it again.

The website still runs from Docker Hub: its repository is being redesigned, so its mirror is off and its
`ImageRepository` and `ImagePolicy` are suspended.

### Adding an image

1. Two clients (or only `ci-<repository>` if its namespace already pulls) in `access/clients/registry.yaml`,
   with their Secrets (step 5) listed in `access/kustomization.yaml` and in the layer that uses them.
2. The repository and its permissions in `permissions.json`.
3. The Git repository in `infrastructure/forgejo/bootstrap/settings.json`, and its Actions Secret mounted in
   `cronjob.yaml`.
4. Its `ImageRepository` and `ImagePolicy`, and `imagePullSecrets` + the comment in the app.

### After a clean install

The registry starts empty: Bia stays in `ImagePullBackOff` until its image is back, and nobody can sign in.
Nothing else depends on it. Copy the deployed version from Docker Hub:

```bash
export SOPS_AGE_KEY_FILE="$PWD/age.key"
VERSION=1.2.0 # the tag in identity/bia/kustomization.yaml
sops -d --extract '["data"]["REGISTRY_PASSWORD"]' secrets/forgejo/actions-bia.yaml | base64 -d |
  docker login registry.xuty.dev -u ci-bia --password-stdin
docker buildx imagetools create -t "registry.xuty.dev/bia:$VERSION" "xutyxd/bia:$VERSION"
docker logout registry.xuty.dev
```

Any other image comes back from Forgejo: run the workflow of its repository by hand (Actions → Run
workflow) and it builds the last version again.

### Space

Old versions are never deleted. To make room, delete a manifest through the API with the `ci-` client of its
repository and then run the garbage collector: `kubectl -n registry exec deploy/registry -- registry
garbage-collect /etc/distribution/config.yml`.

## Backups

Every night at 04:00 a CronJob saves in `/srv/backup/restic`, on the USB disk, encrypted with
`RESTIC_PASSWORD`:

| What | How |
| --- | --- |
| Databases of Ory (accounts, OAuth2 clients, permissions) | `pg_dump`, without stopping anything |
| Forgejo (repositories, attachments, its SQLite database) | Its files, and a consistent copy of the database |

It keeps 7 daily, 4 weekly and 6 monthly copies (`backup/scripts/backup.sh`). Left out on purpose: the images
of the registry (the pipelines build them again) and what is already in Git.

On Sundays at 05:00 another CronJob proves that the last copy can be restored: it reads the whole repository,
checks the database and every Git repository of Forgejo, and restores the dumps in a throwaway Postgres.

The copies are in the same house as the node: they cover a dead disk, a mistake or a bad update, not a fire or
a theft. For the code there is also the mirror on GitHub.

```bash
kubectl -n backup create job --from=cronjob/backup backup-manual   # a backup right now
kubectl -n backup create job --from=cronjob/verify verify-manual   # the restore test right now
kubectl -n backup logs job/backup-manual -c restic                 # ends with the list of copies
```

The next run that ends well deletes them. To repeat one before that:
`kubectl -n backup delete job backup-manual verify-manual`.

### Restore a backup

It replaces what is running with the copy: anything newer than the copy is lost. Everything that uses the data
has to be stopped first; if something is not, the job refuses to start and changes nothing.

```bash
kubectl -n forgejo scale deploy/forgejo --replicas=0
kubectl -n identity scale deploy/kratos deploy/hydra deploy/keto statefulset/kratos-courier --replicas=0

kubectl -n backup create job --from=cronjob/restore restore-now
kubectl -n backup get job restore-now --watch   # until it says Complete or Failed, then Ctrl+C
kubectl -n backup logs job/restore-now --all-containers

kubectl -n identity scale deploy/kratos deploy/hydra deploy/keto statefulset/kratos-courier --replicas=1
kubectl -n forgejo scale deploy/forgejo --replicas=1
kubectl -n backup delete job restore-now
```

Only one part, or an older copy (its id is in the list of the last backup): only what is restored needs to be
stopped.

```bash
# WHAT: all, forgejo or postgres. SNAPSHOT: latest or an id
kubectl -n backup create job --from=cronjob/restore restore-now --dry-run=client -o yaml |
  kubectl set env --local -f - -c '*' WHAT=forgejo SNAPSHOT=latest -o yaml | kubectl create -f -
```

The previous files of Forgejo are not deleted: they stay in `/srv/forgejo/data/.before-restore-<date>`. Delete
them by hand when everything is fine.

**On a new node**: plug in the disk and mount it (do not format it), recover `age.key`
(`age -d -o age.key /srv/backup/keys/age.key.age`), follow the [installation](#installation) with the secrets
that are already in Git, and once every layer is Ready restore as above.

## Observability

[Victoria](https://victoriametrics.com) stores the metrics and the logs: it speaks the same language as
Prometheus with much less memory. Only Grafana is exposed, at `grafana.<domain>`.

- **Who can enter**: the usernames of Ory listed in `role_attribute_path` (`observability/grafana/grafana.ini`),
  as administrators. Any other account is rejected. There is no local user or password.
- **How long it is kept**: `observability/retention.env`. 90 days of metrics and 30 of logs.
- **Dashboards** are JSON files in `observability/grafana/dashboards`. To change one: edit it in Grafana,
  export its JSON and replace the file. Grafana does not save changes that are not in Git.

| Dashboard | What it shows |
| --- | --- |
| Homelab Overview | Home page: alerts, node, cluster, Traefik and tunnels |
| Visits | Who visits the websites, on a map, by domain |
| Deployments | Pipelines, what Flux applied and what it could not |
| Data | Backups, Postgres and the space of each volume |
| Block IO | What the files weigh and take, speed, and damage |
| Surco | What is listened to and from where, whether what is proposed is liked, services outside, and who changed the catalogue |

If Ory or Grafana fail, metrics and logs can still be read from the node, or through an SSH tunnel
(`ssh -L 8428:127.0.0.1:8428 -L 9428:127.0.0.1:9428 <user>@<node>`):

```bash
kubectl -n observability port-forward svc/victoria-metrics 8428   # http://127.0.0.1:8428/vmui
kubectl -n observability port-forward svc/victoria-logs 9428      # http://127.0.0.1:9428/select/vmui
```

### Visits

Nothing is added to the websites: no scripts, no cookies. Traefik writes one line per request
(`infrastructure/traefik`), without the query string, and Cloudflare tells it where the visitor is. A visit is
a page that was served, so images, scripts and errors do not count.

Two settings of the Cloudflare dashboard, in each domain:

1. *Rules → Settings → Managed Transforms → Add visitor location headers*: city and coordinates. Without it
   there is only the country, and the map is empty.
2. Optional. *Rules → Create rule → Request Header Transform Rule*: when `(cf.client.bot)`, set static the
   header `X-Verified-Bot` to `true`. It marks the crawlers that Cloudflare has verified.

A visitor is a crawler if Cloudflare says so or if its `User-Agent` admits it. One that pretends to be a
browser counts as a person: the table "Addresses with most errors" helps to find them, because they usually ask
for pages that do not exist.

The IP address is personal data. It is only in the logs, so it is deleted with them. To stop storing it, remove
`Cf-Connecting-Ip` from `infrastructure/traefik/helmchartconfig.yaml`: only the count of different visitors
is lost.

### Alerts

They arrive at `alerts@<domain>` (`observability/alerts/alertmanager.yml`): one email when something fails, a
reminder every 24 hours and another email when it is solved. The rules are in `observability/alerts/rules.yml`
and the look of the emails, the same as the ones of Kratos, in `email.tmpl`:

| About | When |
| --- | --- |
| Node | A disk over 80 %, less than 10 % of memory free, the backup disk is not mounted |
| Cluster | A container that does not stay up, a service that is not available, a tunnel without connections, metrics that stop arriving |
| Flux | Something in Git that cannot be applied |
| Backups | A failed one, more than 26 hours without a good one, more than 8 days without a restore test |
| Surco | A background task that goes on failing, records that wait for Vitral for an hour |

`rules_test.yml` holds their tests; its first lines say how to run them.

If the whole node is down nobody is left to send the email. Cloudflare can: *Notifications → Add → Tunnel Health
Alert*, in the account.

## Storage

Each service with data uses a static `hostPath` PersistentVolume declared in Git
(`storageClassName: ""`, `claimRef`, `Retain`, `type: Directory`) on its own logical volume.

Why not `local-path` with extra paths: k3s rewrites
`/var/lib/rancher/k3s/server/manifests/local-storage.yaml` on every start, so paths added to
`local-path-config` are lost.

The only manual step is creating the folder with the UID/GID of the container: `fsGroup` does not
apply to `hostPath` volumes. The `spec` of a PVC is immutable: changing it means deleting the PVC.

## Block IO

[Block IO](https://git.xuty.dev/xuty-lab/block-io) stores files and saves what is repeated only once
(`infrastructure/block-io`). **On trial**: the nightly backup does not include it, so it cannot hold the only copy
of anything.

It has no users, so it has no address either: only the node and the API of Vitral can reach it, with its token
(`secrets/block-io/block-io-access.yaml`, header `Authorization: Bearer ...`). From another computer, through an SSH
tunnel (it is `http://localhost:8080` while the command runs):

```bash
ssh -N -L 8080:10.43.0.80:8080 <user>@<node>
```

The dashboard "Block IO" of Grafana shows what the files weigh, what they take and how it is working. Its metrics
start with `blockio_`. The two volumes are also in the dashboard "Data".

### More space

While it is running, and without touching Git:

```bash
sudo lvextend -L +100G /dev/ubuntu-vg/block-io && sudo resize2fs /dev/ubuntu-vg/block-io
```

### Moving the data to another disk

The new disk takes the place of the old one at `/srv/block-io`, so nothing changes in Git. The index stays on the
SSD. `mkfs.ext4` erases the disk: check the device with `lsblk` first.

```bash
# 1. The new disk, in a temporary folder. The first copy is the long one: Block IO keeps running
DISK=/dev/sdX
sudo parted -s "$DISK" mklabel gpt mkpart block-io ext4 1MiB 100%
sudo mkfs.ext4 -L block-io -m 0 "${DISK}1"
sudo mkdir -p /mnt/block-io && sudo mount "${DISK}1" /mnt/block-io
sudo rsync -a /srv/block-io/data /mnt/block-io/

# 2. Stop it and copy what changed meanwhile
flux suspend kustomization infrastructure
kubectl -n block-io scale statefulset block-io --replicas=0
kubectl -n block-io wait --for=delete pod/block-io-0 --timeout=60s
sudo rsync -a --delete /srv/block-io/data /mnt/block-io/

# 3. Swap them: in /etc/fstab, the UUID of /srv/block-io is now the one of the new disk
sudo umount /mnt/block-io /srv/block-io
sudo blkid -s UUID -o value "${DISK}1"
sudo nano /etc/fstab # and "nofail" next to "defaults", so that the node starts without the disk
sudo systemctl daemon-reload && sudo mount /srv/block-io && df -h /srv/block-io

# 4. Start it and check every file
flux resume kustomization infrastructure
kubectl -n block-io scale statefulset block-io --replicas=1
```

`POST /maintenance/verification` reads everything, and `GET` on the same address gives the result. Until it is
fine keep the old volume, which is still intact. Then: `sudo lvremove ubuntu-vg/block-io`.

**On this node** the data is on a 1 TB hard disk with a few bad sectors (serial `Z4Y3PACW`), until there is a good
one. The area around them, 123 MB, is set aside when it is formatted, with their numbers in blocks of 4 KB counted
from the start of the partition (`seq <first> <last> > bad.txt`, and `mkfs.ext4 -b 4096 -l bad.txt`). If
`Current_Pending_Sector` goes over 48, the damage is growing: replace the disk.

```bash
sudo smartctl -A /dev/disk/by-id/ata-ST1000DM003-1ER162_Z4Y3PACW | grep -E "^ *(5|197|198) "
```

If the disk is not mounted the folder `data` is missing and Block IO does not start. That is on purpose: on an
empty folder it would start as if it had never stored anything.

## Vitral

[Vitral](https://git.xuty.dev/xuty-lab/vitral) (`apps/vitral`, `https://vitral.litline.dev`) keeps files in Block IO.
**On trial**, like it, and without backups.

The files do not go through the tunnel: each browser connects directly with `vitral-transfer`, which is in the network
of the node (`hostNetwork`). No port has to be open in the router.

Its role and its database are created by the Job `postgres-vitral` (`database/vitral.yaml`). Until it ends, its pod
restarts. Its password is in two Secrets, one for each namespace: change both, and delete the Job so Flux runs it again.

Its profiles and its first administrators, by username, are declared in `access/administrators/administrators.json`. A
CronJob writes them to Keto every 10 minutes. It never takes one away: the rest of the people are managed in Vitral.

Other applications can keep their files there, each one with a service account. To add one:

1. Its client in `access/clients/`, like `surco.yaml`, with its Secret (step 5) listed in `access/kustomization.yaml`.
2. Its profile in `access/vitral/applications.json`. A CronJob writes it to Keto every 10 minutes, and takes it away from
   any service account that is not there.
3. Its namespace in `apps/vitral/networkpolicy.yaml`.

## Surco

[Surco](https://git.xuty.dev/xuty-lab/surco) (`apps/surco`, `https://surco.litline.dev`) is music by invitation. It keeps
the songs in Vitral, with its service account, and only the records, the covers and the sessions in Postgres. **On
trial**, and without backups.

The music does not go through the tunnel either: it goes between each browser and `vitral-transfer`.

Its role and its database are created by the Job `postgres-surco` (`database/surco.yaml`). Until it ends, the pod of
Surco restarts. Its password is in two Secrets, one for each namespace: change both, and delete the Job so Flux runs it
again.

Its profiles and its first administrators, by username, are declared in `access/administrators/administrators.json`. A
CronJob writes them to Keto every 10 minutes. It never takes one away: the rest of the people are managed in Surco.

### Surco: the links of YouTube

`surco-work` (`apps/surco/work.yaml`) takes the links that wait in "Traer de YouTube", one by one, and leaves drafts. It is
another image of the same repository, `registry.<domain>/surco-work`, always with the version of Surco.

**Why it has a key, and why it is made with an account of Surco.** `surco-work` is a program outside of Surco, so it has to
say who it is each time that it asks for a link or leaves a draft. The key is like a pass that a person lends it: it does
the work in the name of that person, it can only make drafts, and it stops when it expires, when it is deleted in Surco or
when that person loses the permission. Only Surco can make it, and it only shows it once. The Secret is that same key,
encrypted, for the cluster to give it to the pod.

What it needs the first time:

1. **The permission before the image**: `surco-work` in `access/registry/permissions/permissions.json`. The CronJob takes up
   to 10 minutes, and until then the pipeline of Surco cannot push it, so there is no version.
2. **The image**, with the next version of Surco. Flux writes its tag, and until then the pod is in `ImagePullBackOff`.
3. **The key**: in Surco, "Subir música" → "Subir desde un terminal". Whoever makes it needs to be allowed to upload and to
   manage the catalogue, and the drafts are theirs. Until its Secret exists the pod is in `CreateContainerConfigError`, and
   then it starts by itself. The Secret and its line go in the same commit:

```bash
read -rsp 'Key of Surco: ' KEY; echo
./sops-secret.sh -n surco-work -N surco -l SURCO_KEY="$KEY"
unset KEY
sed -i 's|^  # - ../secrets/surco/surco-work.yaml|  - ../secrets/surco/surco-work.yaml|' apps/kustomization.yaml
```

**The key lasts 90 days.** Then the pod does not stay up and the alert arrives. Make another one, and store it with the same
command plus `--edit`. After the commit: `kubectl -n surco rollout restart deploy/surco-work`.

**When every link fails at once**, `yt-dlp` is old, because YouTube changes. Run the workflow of Surco by hand (Actions →
Run workflow), which builds the last version again with the last `yt-dlp`, and then the same `rollout restart`.

## Adding an app

Its image, if it is built here: [Adding an image](#adding-an-image).

1. Create `apps/<app>/` with `namespace.yaml`, a `kustomization.yaml` that uses `../base` with
   `namePrefix: <app>-`, `labels` (`app: <app>`, `includeSelectors: true`), its image in `images`
   (`name: nginx`, the placeholder of the base), and a patch for the ingress host.
2. Reference it in `apps/kustomization.yaml`.
3. Commit: Flux deploys it.

Names get the prefix: the Service of `apps/xuty-dev` is `xuty-dev-app`. Use final names in patches.

## Known gotchas

- **NetworkPolicy selectors must use the real pod labels.** Ory subcharts put their fullname in
  `app.kubernetes.io/name` (hydra-maester is `hydra-hydra-maester`). On k3s a blocking policy shows
  up as *connection refused*, not as a timeout. Check with `kubectl get pod <pod> --show-labels`.
- **A new pod is blocked for a moment.** The k3s NetworkPolicy controller adds a new pod's IP to the
  allowed sets shortly after the pod starts: a request sent in its first second can fail even when a
  policy allows it. Jobs and probes that talk to Ory must retry (or wait a few seconds) instead of
  failing on the first attempt.
- **Kratos `cookies.secure`**: leave it out. The v26.2.0 schema declares a string and the code reads a
  bool; any value prevents Kratos from starting. Kratos sets `Secure` itself outside `--dev` mode.
- **Oathkeeper**: an enabled handler without its `config` fails validation and the pod does not start.
- **Service links**: Kubernetes injects `<SERVICE>_PORT=tcp://...` variables for every Service of the
  namespace. If an image reads a variable with that name, set `enableServiceLinks: false`.
- **`prune: true`**: deleting a manifest from Git deletes the resource from the cluster. Data on
  `Retain` volumes survives. This includes Flux itself: `bootstrap/flux-system` is reconciled too.

## Roadmap

1. Ory working end to end on a clean node. Done.
2. Forgejo in the cluster as the source of truth for Git (login through Ory), with a push
   mirror to GitHub. Done.
3. Self-hosted container registry protected by Ory, Forgejo Actions with a shared BuildKit, image
   automation. Done.
4. Nightly backups on another disk, with a weekly restore test. Done.
5. Observability (VictoriaMetrics + Grafana with login through Ory) on static volumes. Done.

## License

[AGPL-3.0](./LICENSE)
