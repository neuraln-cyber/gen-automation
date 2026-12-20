# New Set operator flow

The set library shows active work first and loads 100 sets at a time.
Press / to filter this page, or Enter to search all set and project names.
Open a generating set for live progress. Queued and submitted attempts are
distinct from a worker that is actually generating. Finished sets link back
to their review; the export page has shortcuts for clean copies, MEGA and ZIP.

To start from an old image, open the set and choose **Use in New set** on that
image. This loads its verified generation details and opens an editable draft
in the same tab, not a queued job. Check the imported seed, LoRAs, workflow and
any missing-model warnings before submitting. If exact settings are unavailable,
the dashboard shows an error rather than substituting another image.

Review keeps all images in the sort and bulk selection index. The first 40
unannotated cards have their controls immediately; the rest load while scrolling
or on fullscreen navigation. With JavaScript disabled, use the full-controls
link. Progress updates trigger new previews; a slower reconciliation check
catches late arrivals.

Owners and administrators create a generation set at `/dashboard/new-set`.
Describe characters in the prompts. The form lists compatible checkpoints,
up to eight Illustrious or sixteen Anima LoRAs, and reviewed workflow profiles. Prompts may include
current `__wildcard__` tokens; the exact wildcard
versions are frozen into the release when the form is submitted.

`/dashboard/experiments/new` renders this same form and submission contract as
Experiment Lab. Its only additional behavior is the deployment-wide warm GPU
panel: the first Lab submission starts or touches the bounded warm lease, and
the status page offers a one-click path back to queue another independent batch
plan. A submission opens the default 15-minute follow-up window; operators may also
prewarm that window or explicitly start the 90-minute Focus session while iterating.
Experiment Lab has no comparison
variants or Lab-specific image-count
cap; Automation's existing form, provider-job, storage, deliverability, and
budget invariants remain authoritative.

The browser presents this as a settings-first builder. Operators choose one
shared generation profile and image-quality configuration, then queue up to 50
ordered batch cards. Every batch has its own label, image count, prompt and
wildcards, optional negative/detailer overrides, and optional starting seed.
The **Characters in each image** control supports the established single flow,
Controlled Duo, or capability-gated Controlled Trio. Use the A/B identity
prompts for Duo and A/B/C for Trio. Trio is offered
only when an approved workflow explicitly declares `controlled_trio_v1`, and
its first contract supports Balanced isolation only.

Controlled compositions separate persistent identity/appearance, individual
pose, local negative direction, combined group interaction, and camera. A and B
have independent freeform fields; Trio adds the same fields for C. Operators
may freely describe each character's pose and a complete coordinated pose for
the pair or trio. The layout selector controls disjoint identity-region guides,
not a fixed pose menu, and it does not promise deterministic body geometry.
**Auto / flexible** leaves the most compositional freedom.

Current wildcard tokens can be inserted directly into any A/B/C identity,
pose, or negative field and into the group interaction or camera. For a
multi-character pose wildcard, each line should be one complete coordinated
pose for all participating characters. The exact wildcard versions and their
resolved generation evidence are frozen with the release.

The set-level controlled fields are reusable defaults across the ordered queue.
Each batch may override identity, pose, negative, interaction, or camera fields:
leaving **Override** off inherits the default, enabling it with text replaces
the default, and enabling it with a blank value explicitly clears the inherited
field. This lets consecutive small batches change individual or shared poses
without re-entering the character prompts or rebuilding the Automation/Lab form.
No custom extension is installed for these controls.
For large sets, **Build a large wildcard queue quickly** accepts one compact
`image-count wildcard-name` line per stage. For example, `50 sfw`, `100 nnsfw`,
`50 nsfw`, `20 oral`, `100 reworked`, and `20 group` creates all six batch cards
in exactly that order while copying the shared starting prompt into each one.
**Append to batches** keeps the existing draft and adds the sequence at the
end, naming duplicates separately. **Replace batches** builds a fresh list.
**Undo delete** restores the last removed row while this draft is open.
With multiple batches, set a count, orientation or both and choose **Apply to
all**. Blank values leave that setting alone. **Undo** restores the prior
values until the affected fields are edited or the draft replaced. Neither
operation changes prompts, seeds, LoRAs or previously queued jobs.
The summary shows the model, base dimensions, sampler, image count, and GPU
jobs. Select a batch in the summary to jump to its prompt. Swap width and
height in Image settings to rotate the base canvas. The maximum final set
follows the image plan up to the supported release size. Unknown wildcard
tokens are highlighted before submission.

Every queue keeps the exact requested batch image counts. **Images per GPU job**
is an upper limit, not a multiplier for small batches. For example, eleven
two-image batches with a limit of 25 produce eleven jobs of two images.
Prompt size is checked against the actual job size for each batch. Lowering
the limit can fit longer prompts without reducing the total image count.
Jobs of up to eight outputs carry the
full signed request inline; larger jobs carry a signed, immutable reference to
the same bounded request in private object storage. The provider-facing queue
message therefore remains below 256 KiB without changing the requested image
count.

The configured final-set size is a maximum review goal, not a requirement to keep
every generated master. An open review can be completed with any non-empty accepted
subset up to that goal. Completion atomically freezes only those accepted masters
and records their actual count for both the deterministic Patreon handoff and
the extracted full-resolution MEGA folder; unaccepted and undecided raw masters
remain available in private storage.

Named settings presets are stored on the current device. They include the
composition mode, controlled prompts, checkpoint, workflow, ordered LoRA stack and weights,
sampling, dimensions, shared prompt defaults, refinement controls, GPU batch
size and the ordered batch queue. Older settings-only presets are still
supported. Export and import use JSON. Choose the presets to bring in before
applying the import; matching entries get a new ID and/or name, never
overwriting existing entries. Storage is limited by the browser's quota.

Exact pose-map guidance is intentionally outside this release. A future opt-in
ControlNet path would need reviewed model and pose-map artifacts, explicit
signed inputs, and a separate canaried worker because it is expected to add
roughly 2.5 GB to cold-start downloads. The dashboard must not imply that this
uninstalled capability already exists.

The complete in-progress automation is also autosaved as a device-local draft,
including its ordered prompt queue. It is restored after refresh or session
interruption. A normal Automation draft is cleared after the successful status
page loads. An Experiment Lab submission instead retains the reusable profile and
prompt queue while clearing its title, slug, and submission identity, so the next
test cannot collide with or replay the queued run. Either draft can be cleared
explicitly by the operator.

The form also freezes Clip skip (default `2`), separate face-detailer positive
and negative prompts, and the face mask feather control used as the closest
Impact Pack equivalent to ADetailer's mask blur. Width and height accept
multiples of eight while preserving the existing downstream pixel limits.
The default FaceDetailer maximum size is `1536` with crop factor `1.5`, matching
the sharper A1111 comparison preset.

One submission creates the default `main` project when the database has no
projects, creates and freezes the release specification, revalidates all
server-owned approvals, and expands the deterministic generation jobs. The GPU
scheduler uses the frozen job ordinal after priority, so equal-priority jobs are
submitted in queue order rather than database insertion order. New studio releases skip quality analysis, even
when legacy scoring is enabled. Review uses a frozen manifest of saved images
for integrity, with batch-order and reverse sorting; scores are not displayed.
Existing versioned review decisions and exports are not rewritten. The
browser command is CSRF-protected and carries a signed idempotency key, so a
retry of the same form does not duplicate the release or jobs.

After a successful submission the browser opens
`/dashboard/releases/{release_id}/status`, which shows the frozen digest, plan
size, expected raw outputs, and job-state counts. No provider credential is
needed for this preparation step; queued jobs begin when the cloud GPU
controller is enabled.

The status page distinguishes jobs awaiting provider pickup, jobs reported
running and results being verified. Its activity strip uses the last available
master, not the age of the page. A pace and approximate time remaining appear
only while running, with at least four saves spanning 30 seconds in the last
five minutes. Sparse, stale or near-simultaneous samples suppress estimates.
The ten-minute notices are informational; they never restart a worker or
resubmit a job. While generating, **Use in New set** on a saved result opens
its settings as an editable draft. A late save slots into the planned order.

In open review tasks with multiple batches, the batch dropdown combines
with decision and X filters. **Select visible** respects both filters; use
**Clear hidden** to remove previous selections outside the current view.
The keep-undecided shortcut applies to the selected batch, or the whole set
when all batches are shown. Finishing and packaging still cover the whole set.
