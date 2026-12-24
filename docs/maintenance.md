# Retention and PyPI cleanup

## Review retention before applying it

Use the authenticated entry point for a read-only report:

```sh
uv run --locked python signed_retention.py --scope engine --dry-run --old-naming --output retention-report.json
```

Before external adoption, keep the signed Stable and Nightly targets, active
`Dinkster/feature/node-declaration` bases, Desktop tools and pending releases.
Register additional active builds in `consumer-pins.json` under `inFlightMirrors`
by consumer name with `scope` (`engine`, `tools` or `base`) and the publication's
`identity` (`sha256:` plus 64 lowercase hex digits). Remove the pin when the
build retires or a channel takes over. Revisit rollback windows before onboarding
external users. A GitHub asset URL alone does not establish independence from R2.
Pack preparation and proposal intake on both dinkster-nodes targets resolve
the engine tag through the mirror index before fetching GitHub assets. Retain
the indexed manifest and its selected bases even after the channel advances.

Before cleanup, run both resolvers against the proposed remaining indexes for
active PRs too. Direct lock downloads that never consult mirror metadata need
no R2 copy.

Pass `--registry-inventory FILE` with a fresh, complete read-only export from
the registry operator. Keep the file local. The public pack list omits stored
scan engines and unfinished work. Without the export the mirror report blocks
all deletion candidates. Compare the report's revision and inventory digest
with a fresh snapshot under the publication lock. Stop on drift or missing
coverage. The lock does not serialize registry submissions.

Require `complete: true`, full deployed `revision.web.commit` and
`revision.scanner.commit`, and three arrays: `releases`, `candidates` and
`activeInstalls`. Include independent row counts under `totals` with the same
three names. Group identical bindings with a positive `count`. Each group has
`bases` (variant to `baseId`). Exclude credentials, customer data and object
keys. Never report unknown coverage as an empty array or unknown locks as `{}`.

- Releases include `state` and original `scan_engine` (null or `commit` and
  `manifestDigest`). Even active releases record historical scan evidence.
  Pending release states block review until their work can be accounted for.
- Candidates include `kind`, `status` and their own `scan_engine`. Accepted
  and rejected results are history. Group rescans by `rescan_channel` too.
  Explicit JSON null means static/security checks only, even if the candidate
  carries a historical engine. Missing or unknown channels block review.
  `"stable"` means the registry assigned the exact signed Stable target before
  enqueueing. Retain that engine until completion, even if Stable advances.
  Use `{}` for an API-only probe. Never infer locks from a parent release or
  substitute a channel for a missing target. Unfinished uploads retain their
  own assigned engine and lock bindings independently of rescan mode.
- Active installations include the actual selected `engine` (`commit` and
  `manifestDigest`) and nonempty selected `bases`. Inventory these separately;
  neither release visibility nor an elapsed scan date establishes installation.

The `release-retention` artifact is a mirror-only report. It cannot authorize
the combined GitHub and bucket pruner. Recheck active builds and shared dev
hashes against a fresh inventory before reviewing an exact object list. Under
the publication lock, conditionally update and read back the affected indexes,
then recheck each object's identity immediately before removing it. Preserve
GitHub releases, tags and base ordering metadata. Stop on drift or a lost lock.

## Exceptional deletion approvals

The six base paths explicitly retired in
[the base retirement ruling](https://github.com/Kosinkadink/comfy-vibe-station/issues/622#issuecomment-6891849825)
are not granted predecessor grace; old tagged engines do not protect those
bases for fresh installs.

The sole approved manifest-less deletion is mirror-only:
`engine/ba724c0e9d6db6e0f5c701040132ce482dbf700e74d73fd441c5b5090a54cee5`.
Its [approval](https://github.com/Kosinkadink/comfy-vibe-station/issues/923#issuecomment-6891744766)
is bound to the authenticated 165-object, 623,381,189-byte inventory in
[the evidence packet](https://github.com/Kosinkadink/comfy-vibe-station/issues/911#issuecomment-6889860050).
Do not generalize this exception to other incomplete directories or use it to
delete a GitHub release/tag or rewrite an engine index. Other manifest-less
publications remain protected. The exact approval and inventory guards are
implemented in `retention.py`.

## PyPI development wheels

First produce the authenticated read-only retention report above. Then run:

```sh
uv run --locked python pypi_inventory.py \
  --retention-report retention-report.json \
  --output retained-pypi-pins.json

uv run --locked python pypi_cleanup.py \
  --inventory retained-pypi-pins.json \
  --output pypi-cleanup-report.json \
  --markdown-output pypi-cleanup-report.md
```

The issue owner posts the Markdown for the user to review and delete the listed
releases through the PyPI web UI. The cleanup command has no deletion or yank
operation and does not use a GitHub token; the inventory producer uses read-only
GitHub access. Registry packs and `dinkster-pack-helpers` are outside this
listing. Selection and completeness checks live in `pypi_inventory.py`,
`pypi_cleanup.py` and their tests.
