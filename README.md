# [xuty.dev](https://xuty.dev)

A personal homelab built on GitOps and Infrastructure as Code: a single k3s node fully managed by
FluxCD from this repository.

All traffic enters through a Cloudflare Tunnel, so no port is open on the router or the node. Secrets
are committed encrypted with SOPS + age. Identity and permissions are delegated to the
[Ory](https://www.ory.sh) suite: one source of truth for people and machines.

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
                       │   Flux CD <── GitHub (public mirror, today)     │
                       └─────────────────────────────────────────────────┘
```

## Repository layout

```
bootstrap/
  k3s/config.yaml            k3s server configuration (copied to the node before installing k3s)
  flux-system/
    gotk-components.yaml     Flux controllers (flux install --export)
    gotk-sync.yaml           Git source + root Kustomization (./clusters/homelab). Applied once by hand.
clusters/homelab/
  cluster-settings.yaml      Values of this cluster (BASE_DOMAIN), read by every layer
  <layer>.yaml               One Flux Kustomization per layer: dependsOn, SOPS decryption, substitutions
prerequisites/               Secrets other layers read with postBuild.substituteFrom (ory-credentials)
database/                    Shared PostgreSQL (static PV)
identity/                    Ory suite with HelmReleases: kratos, hydra (+maester), keto (OPL), oathkeeper (+maester)
access/                      Resources that USE Ory: Oathkeeper Rules (today only a sentinel rule)
infrastructure/              Platform services: cloudflared
apps/                        base/ (generic Deployment/Service/Ingress) + one folder per app
secrets/<namespace>/         Kubernetes Secrets encrypted with SOPS (one file per Secret)
*.sh                         install-sops.sh, setup-sops.sh, sops-secret.sh
```

A resource that is not listed in its `kustomization.yaml` is not deployed. A `kustomization.yaml` that
lists a file that does not exist breaks its whole layer: commit Secrets together with the manifests
that use them.

### Flux layers and why they are separated

```
prerequisites ──> database ──> identity ──> access
infrastructure ──> apps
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

### Values of the cluster in one place

`clusters/homelab/cluster-settings.yaml` holds `BASE_DOMAIN`. Every layer reads it with
`postBuild.substituteFrom`, so manifests use `${BASE_DOMAIN}` (`oauth.${BASE_DOMAIN}`, …). To install
this repository on another domain, that file is the only one to change.

Only the `${VAR}` form is substituted. Shell scripts embedded in manifests must use `$VAR`, or carry
the annotation `kustomize.toolkit.fluxcd.io/substitute: disabled`.

## Stack

| Component | Version | Purpose |
| --- | --- | --- |
| k3s | v1.37.4+k3s1 | Lightweight Kubernetes. Bundles Traefik, CoreDNS, containerd, flannel. |
| Flux CD | v2.10.2 | GitOps controllers. |
| SOPS + age | sops 3.13 | Secrets encrypted in Git, decrypted by Flux in the cluster. |
| Traefik | bundled with k3s | Ingress controller (entrypoint `web`, HTTP: Cloudflare terminates TLS). |
| cloudflared | 2026.12.2 | Cloudflare Tunnel client. |
| PostgreSQL | 17.12-alpine | Database of Ory. |
| Ory Kratos / Hydra / Keto / Oathkeeper | charts 0.64.0 (v26.2.0) | Identity, OAuth2/OIDC, permissions, access decisions. |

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
`age.key` in a password manager: without it, the secrets in Git are unreadable.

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
```

Secrets that come from an external service are better written to a temporary env file, so they do
not end up in the shell history:

```bash
# SMTP for Kratos (recovery and verification emails), e.g. Resend: smtps://resend:<api-key>@smtp.resend.com:465
# Cloudflare Tunnel token (step 6)
umask 077
printf 'KRATOS_SMTP=%s\n' 'smtps://resend:re_...@smtp.resend.com:465' > /tmp/smtp.env
./sops-secret.sh -n kratos-smtp -N identity --env-file /tmp/smtp.env
printf 'CLOUDFLARE_TOKEN=%s\n' 'eyJhIjoi...' > /tmp/tunnel.env
./sops-secret.sh -n cloudflared-credentials -N cloudflared --env-file /tmp/tunnel.env
shred -u /tmp/smtp.env /tmp/tunnel.env
```

Change a value later without ever writing the file in plain text:

```bash
./sops-secret.sh -n postgres-credentials -N database -l POSTGRES_PASSWORD="$(openssl rand -hex 32)" --edit
./sops-secret.sh -n postgres-credentials -N database --edit   # opens sops edit
```

Never run `sops --decrypt --in-place`: a plain-text Secret in the working tree ends up in a commit.
`--dry-run` prints the Secret in plain text: use it only to check, never paste its output.

### 6. Cloudflare Tunnel

In *Cloudflare Zero Trust → Networks → Tunnels → Create a tunnel (Cloudflared)*, name it and copy its
token (`eyJhIjoi...`) into the `cloudflared-credentials` Secret (step 5).

The tunnel is remotely managed: its routes live in the Cloudflare dashboard, not in Git. Add two
*published applications*:

| Subdomain | Domain | Service URL |
| --- | --- | --- |
| (empty) | `xuty.dev` | `http://traefik.kube-system.svc.cluster.local:80` |
| `*` | `xuty.dev` | `http://traefik.kube-system.svc.cluster.local:80` |

The empty subdomain is the root domain (Cloudflare uses CNAME flattening); `*` covers every subdomain.
Check that both DNS records exist and are proxied. The free plan only certifies one level of
subdomains: use flat names (`api-auth.xuty.dev`, not `api.auth.xuty.dev`).

### 7. Bootstrap Flux

Commit and push everything first: Flux reads the repository, not your working tree.

```bash
# Flux controllers (CRDs + deployments)
kubectl apply -f bootstrap/flux-system/gotk-components.yaml
kubectl wait --for=condition=ready pod -l app.kubernetes.io/part-of=flux -n flux-system --timeout=180s

# Private age key, so Flux can decrypt the secrets
kubectl create secret generic sops-age --namespace=flux-system --from-file=age.agekey=age.key

# Git source + root Kustomization. From here on, Flux manages the cluster.
kubectl apply -f bootstrap/flux-system/gotk-sync.yaml
```

The repository is public, so Flux needs no credentials to read it.

### 8. Verify

```bash
flux get kustomizations          # every layer Ready
flux get helmreleases -A         # kratos, hydra, keto, oathkeeper Ready
kubectl -n identity get pods
curl -s https://api-auth.xuty.dev/health/ready     # Kratos
curl -s https://oauth.xuty.dev/.well-known/openid-configuration | head -c 300   # Hydra
```

## Identity (Ory)

| Component | Role | Exposure |
| --- | --- | --- |
| Kratos | Identities, login, registration, recovery, verification | `api-auth.<domain>` (public API only) |
| Hydra | OAuth2 / OpenID Connect provider | `oauth.<domain>` (public endpoint only) |
| Keto | Permissions (OPL model in `identity/keto/namespaces.keto.ts`) | Internal |
| Oathkeeper | Access decisions (Decision API, used by Traefik ForwardAuth) | Internal |

- The admin APIs of Kratos (4434) and Hydra (4445) are **never** exposed. NetworkPolicies limit which
  pod can reach which port.
- The login/consent UI is served by the identity UI at `auth.<domain>` (work in progress). Until it is
  deployed, the API flows of Kratos, `/sessions/whoami` and the `client_credentials` grant of Hydra
  work, but browser flows and `authorization_code` do not.
- **Protecting a service with Ory** (no auth in the service itself): Traefik asks Oathkeeper's Decision
  API (ForwardAuth) on every request. Hydra answers *who are you* (one OAuth2 client per actor,
  declared as an `OAuth2Client`), Keto answers *what can you do*. Oathkeeper's proxy (4455) is not used:
  it always strips the trailing slash of the path, which breaks services such as a Docker registry.
- **Oathkeeper is only Ready with at least one access rule** (`/health/ready` answers "No rules
  found." otherwise, and it cannot be disabled). `access/oathkeeper-sentinel-rule.yaml` keeps one
  deny-all rule on the reserved `sentinel.invalid` host: keep it even once real rules exist.
- The database passwords live only in `ory-credentials`. Git only contains templates with `${...}`.

> The Postgres image runs `database/configmap-initdb.yaml` only on its first start, with an empty data
> directory. A role or database added later must be created by hand, or the data folder emptied.

## Storage

Each service with data uses a static `hostPath` PersistentVolume declared in Git
(`storageClassName: ""`, `claimRef`, `Retain`, `type: Directory`) on its own logical volume.

Why not `local-path` with extra paths: k3s rewrites
`/var/lib/rancher/k3s/server/manifests/local-storage.yaml` on every start, so paths added to
`local-path-config` are lost.

The only manual step is creating the folder with the UID/GID of the container: `fsGroup` does not
apply to `hostPath` volumes. The `spec` of a PVC is immutable: changing it means deleting the PVC.

## Adding an app

1. Create `apps/<app>/` with `namespace.yaml`, a `kustomization.yaml` that uses `../base` with
   `namePrefix: <app>-` and `labels` (`app: <app>`, `includeSelectors: true`), and patches for the
   image and the ingress host.
2. Reference it in `apps/kustomization.yaml`.
3. Commit: Flux deploys it.

Names get the prefix: the Service of `apps/xuty-dev` is `xuty-dev-app`. Use final names in patches.

## Known gotchas

- **NetworkPolicy selectors must use the real pod labels.** Ory subcharts put their fullname in
  `app.kubernetes.io/name` (hydra-maester is `hydra-hydra-maester`). On k3s a blocking policy shows
  up as *connection refused*, not as a timeout. Check with `kubectl get pod <pod> --show-labels`.
- **Kratos `cookies.secure`**: leave it out. The v26.2.0 schema declares a string and the code reads a
  bool; any value prevents Kratos from starting. Kratos sets `Secure` itself outside `--dev` mode.
- **Oathkeeper**: an enabled handler without its `config` fails validation and the pod does not start.
- **Service links**: Kubernetes injects `<SERVICE>_PORT=tcp://...` variables for every Service of the
  namespace. If an image reads a variable with that name, set `enableServiceLinks: false`.
- **`prune: true`**: deleting a manifest from Git deletes the resource from the cluster. Data on
  `Retain` volumes survives.

## Roadmap

1. Ory working end to end on a clean node.
2. Forgejo in the cluster as the source of truth for Git (login through Ory), with push mirrors to
   GitHub. Flux switches its source to Forgejo.
3. Self-hosted container registry protected by Ory, Forgejo Actions with a shared BuildKit, image
   automation.
4. Observability (VictoriaMetrics + Grafana with login through Ory) on static volumes.

## License

[AGPL-3.0](./LICENSE)
