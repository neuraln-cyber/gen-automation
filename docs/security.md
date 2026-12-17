# Security and trust boundaries

## Content and operator responsibilities

New Set and Experiment Lab use prompts, not a character registry. Planning
and dispatch check model licences and workflow integrity. Frozen v1/v2
releases retain their original evidence checks. The operator must ensure:

- all depicted characters are clearly adult;
- no subject is canonically minor, minor-presenting, age-ambiguous, or an
  "aged-up" version of a minor;
- no real-person sexual likeness is used without documented consent;
- commercial derivative and distribution rights are documented for every
  copyrighted character or franchise; popularity or "fan art" labeling is not
  treated as permission;
- the checkpoint and every LoRA are approved for the intended commercial use;
- the configured cloud, storage, and publishing providers permit the workload;
- the operator's jurisdiction permits production and distribution.

These are metadata and human-governance controls. An image classifier is not an
acceptable substitute for age, consent, rights, or jurisdiction verification.

## Trust boundaries

1. The public internet is untrusted.
2. The browser is untrusted after every request.
3. SaladCloud workers are ephemeral and not trusted with long-lived credentials.
4. Provider webhooks and callbacks are untrusted until authenticated.
5. User-supplied workflow files and custom nodes are code and require review.
6. Object names and metadata are untrusted input.
7. Published remote state can diverge from local state.

## Secrets

- Secrets are never committed, logged, embedded in images, or written into
  workflow JSON.
- Production startup fails if placeholder/default secrets are detected.
- The control plane receives provider credentials through its deployment secret
  store.
- GPU workers receive short-lived, job-scoped output URLs and a separate
  bootstrap-only model identity restricted to `GetObject` on approved artifact
  objects.
- Separate identities are used for control plane, worker, backup, and human
  administration.
- Keys are scoped to the narrowest resource and operation possible.
- Rotation never requires rebuilding an image.
- Production and non-production use different credentials and data stores.
- Provider tokens are redacted from headers, query strings, exceptions, and
  structured logs.
- Model credentials are scrubbed from the worker environment after verified
  bootstrap and are never inherited by ComfyUI or the embedded queue forwarder.
- The controller signs jobs with Ed25519. Its private key never enters Salad;
  workers receive only public verification keys, so a compromised worker cannot
  mint jobs accepted by another worker.
- Worker bootstrap secrets are created and injected only for
  staging/production deployment; local control-plane development does not
  require them.
- Deployment-secret-store values enter the controller as `SecretStr` settings
  and are resolved only into an explicit Salad worker binding allowlist while
  constructing the container-group request. The resolver is not exposed on app
  state and is cleared after the controller stops.

## Storage

- Buckets and objects are private by default.
- Browser access uses short-lived presigned URLs.
- Raw masters cannot be overwritten in place.
- Workers upload only to predetermined staging keys and cannot list the bucket.
- Checksums are verified before an asset becomes available for review.
- Lifecycle rules may delete quarantined rejects only after the configured
  recovery interval.
- Backups are encrypted under a separate credential and failure domain.

## Application access

- The control-plane container serves plain HTTP and disables Uvicorn proxy
  header rewriting. TLS is mandatory at the trusted ingress outside local
  development, and direct access to the container port is restricted to that
  ingress.
- Staging and production startup requires nonempty trusted-proxy CIDRs plus
  explicit assertions that ingress authentication rate limits and request
  guards are deployed. Request guards bound request-body and header sizes,
  connection concurrency, and request timeouts, including chunked requests
  without `Content-Length`.
- Trusted-proxy CIDRs contain only the ingress source addresses, never an entire
  VPC or broad internal network. A compromised workload inside a trusted range
  could otherwise spoof a client address.
- Login ignores forwarded addresses from an untrusted direct peer. A trusted
  peer must supply a bounded, valid IP-only `X-Forwarded-For` chain, which is
  evaluated from right to left; missing or malformed chains fail closed. The
  ingress must overwrite client-supplied forwarding headers or append its
  socket-observed client address.
- The synthetic local-owner authentication bypass defaults off, is allowed only
  in local/test environments, and is mutually exclusive with real
  authentication.
- Administrative sessions use secure, HTTP-only, same-site cookies.
- Passwords use Argon2id.
- Login, secret changes, publication, deletion, and role changes require recent
  authentication.
- State-changing browser requests require CSRF protection.
- Rate limits apply to authentication, signed-URL issuance, and webhooks.
- TOTP is mandatory for every production administrative login and
  reauthentication.
- On the staging dashboard only, an operator may explicitly select one enrolled
  owner by immutable account UUID with `GEN_AUTOMATION_AUTH_DASHBOARD_PASSWORD_OWNER_ID`.
  This owner's regular browser sign-in then needs only their username and password.
  A stolen password can grant ordinary dashboard access. Keep the authenticator:
  password-only sessions cannot perform actions requiring recent authentication
  until the owner completes the existing password + TOTP check. Other accounts
  and direct API logins still require TOTP. Remove the setting to restore the
  normal sign-in form and reject existing password-only sessions on their next request.
- Normal administrator invitations require an owner with `MANAGE_USERS`,
  same-origin and CSRF proof, and recent authentication. The 256-bit capability
  is returned only once, stored only as SHA-256, bounded by expiry, and accepted
  only in JSON request bodies.
- Invitation creation never returns a TOTP seed. A valid capability must first
  be proved to the JSON inspection endpoint; one-time completion rebinds the
  encrypted seed from enrollment-ID AAD to administrator-ID AAD and wipes the
  enrollment copy.
- ComfyUI and its manager are not exposed publicly.

## Supply chain

- Production model files use Safetensors; pickle-backed model formats fail
  validation unless converted in isolation.
- Custom nodes are disabled in the first production worker; every base and
  source image is pinned by immutable digest or revision.
- ComfyUI Manager and runtime node installation are excluded from production.
- Containers run as non-root and read-only where supported.
- CI scans dependencies, container images, SBOMs, and committed content for
  secrets. The secret scan uses the checksum-pinned Gitleaks CLI over complete
  reachable Git history, with findings fully redacted in logs. It also decodes
  encoded material and inspects one archive layer. Its sole allowlist entry is
  constrained to one exact non-secret test fixture. CI rejects shallow history
  and Git blobs over the scanner's 20 MiB per-file limit instead of silently
  leaving either content class unscanned.

A passing scan is a preventive guard, not evidence that credentials are safe.
If a secret is committed, revoke or rotate it immediately before removing it
from the repository and history. Deleting it in a later commit does not remove
it from earlier commits. Review the pinned scanner and detection rules during
dependency maintenance; do not replace the exact pin with `latest`.

### Worker runtime security updates

Worker security maintenance preserves the immutable PyTorch/CUDA base and
model-facing dependency pins. The hash-locked `requirements-worker-security.lock`
replaces inherited Pillow, certifi and uv packages in the base environment as
well as updating the application locks. Conda-owned copies are uninstalled by
Conda before replacement; removing package metadata alone is not remediation.
The installer hashes the installed PyTorch, torchvision and torchaudio files
before and after and fails on changes.
The image-worker base's externally-managed Python marker is retained. A
build-only pip override is permitted only for its `/usr` Python 3.12 interpreter
and target wheels under `/usr/local/lib`; distro-owned packages are rejected.

The I2V Python patch uses the exact local archives in
`scripts/i2v-python-security-lock.json`, with Docker and installer SHA-256
verification. Installation is offline without dependency solving. Twelve conda-forge
archives update Python and only its required support libraries, retaining the
base's GCC, CUDA and ML packages. The cffi binding is rebuilt for the required
libffi ABI and smoke-tested in the patched interpreter. Python's required libxcrypt
library is pinned and exercised through its native crypt binding. The lock records the
actual archives' metadata, not potentially different hotfixed channel API bounds. Before installation and
again in a fresh interpreter, the installer validates forward dependencies,
optional constraints and reverse edges from retained packages. Protected ML
files and unrelated Conda records must remain byte-identical. The queue forwarder uses
a checksum-verified patch restricted to `go.mod` and `go.sum`, followed by module
verification, tests and a readonly module build.

The actual I2V build inventory also identified an obsolete Python 3.11.14
executable and library in the inherited Conda package cache. After verifying the
patched interpreter, the installer removes only that exact version/build cache,
checking its metadata, the installed replacement, resolved directory boundaries,
and the absence of retained file or directory symlinks into it. Other caches are
not force-cleaned. Runtime verification and protected-file hashes run again
after removal; deleting metadata alone or suppressing the finding is not a fix.

These updates still require the full container builds, native CPU/runtime-user
contracts and mandatory SBOM security scans. Local tests are not a substitute for
those Linux build checks. CI retains the six build-only SBOMs for seven days,
including after a scan failure, so remaining installation paths can be diagnosed
from the actual inventory without suppressing findings. No production data is included.
Security dependency remediation is not proof of a cure
for generation failures or of unchanged visual output; no model, recipe, LoRA,
seed or sampling settings are changed by these build steps.

## Webhooks and callbacks

- Verify provider signatures over the raw request body where supported.
- Reject stale timestamps and replayed event IDs.
- Store the event before processing it.
- Treat ordering as undefined.
- Return success only after durable receipt, not after full processing.

## Audit

Audit records are append-only and include:

- actor or service identity
- action
- affected resource and version
- timestamp
- correlation and idempotency IDs
- before/after security-relevant fields
- client and provider request identifiers

Secrets, prompt text marked private, presigned URLs, and raw authentication
headers are redacted.

Prompts, thumbnails, images, signed URLs, and request bodies are not sent to
third-party analytics or error-reporting services.

## Recovery

- Database backups are automated and restoration is tested.
- Object inventory is periodically reconciled with database asset records.
- Provider publication state is reconciled using stored remote IDs.
- A global kill switch prevents new GPU allocation and publication.
- Per-provider circuit breakers stop retry storms and unexpected spending.
- Budgets are enforced locally even when provider limits also exist.
