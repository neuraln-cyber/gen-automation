# Compliance registry

Generation planning and dispatch require current server-owned approvals for
the checkpoint, every LoRA, and the workflow. Dashboard sets and experiments
use release schema v3. They do not select, register, or infer characters.
Frozen v1/v2 releases and existing Storybook contracts retain access to
historical character evidence; the registry API no longer manages it.

The registry records an evidence digest and the administrator who made each
decision; evidence documents themselves remain in the operator's controlled
legal-record system.

## Operator contract

- Only active `OWNER` and `ADMIN` users can mutate the registry.
- Mutations require a recently authenticated session, same-origin request,
  cookie-bound CSRF token, and an `Idempotency-Key`.
- A checkpoint or LoRA must have commercial/adult-use approval and a verified
  Safetensors artifact.
- A workflow approval freezes its SHA-256, object key, version, and reviewed node
  classes.
- Reapproval creates a new version and revokes the superseded current version.
  Repeating an identical command is idempotent and does not create another row.
- Revocation immediately removes the record from current approval lookup. It does
  not delete history or evidence digests.

The mutation endpoints are:

```text
POST /api/v1/compliance/model-artifacts
POST /api/v1/compliance/workflows
POST /api/v1/compliance/model-artifacts/{approval_id}:revoke
POST /api/v1/compliance/workflows/{approval_id}:revoke
```

Current approvals can be inspected by an owner or administrator at:

```text
GET /api/v1/compliance/model_artifact
GET /api/v1/compliance/workflow
```

Do not paste contracts, access tokens, private evidence, or credentials into
chat, release prompts, logs, or Git. Store evidence documents in the designated
private legal-record system and register only bounded references and SHA-256
digests.
