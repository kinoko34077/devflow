# Retained Pages transfer (central native entry)

Use only an independently admitted immutable devflow action commit, on an already
protected main push in a fresh GitHub-hosted Linux job. The caller checks out the
event SHA before running any project code, with credentials not persisted. It
provides the absolute protected producer profile and its independently approved
SHA-256; the profile schema is the existing `ci_retained_pages_cli.read_profile`
contract. A profile or digest controlled by arbitrary PR code is not authority.
A protected caller, approved producer recipe and exact source must be established
separately; branch protection and an immutable action ref alone do not prove them.

The existing shared predicate identifies the newest successful same-repository PR
producer for the exact current merged tree. The native action downloads only that
artifact by its ID, run and repository using the current job token, verifies the
raw ZIP and the original tar, reobserves source identity, and uploads that
unchanged tar to the current run with the native Pages artifact name. It never
deploys or grants merge or publication authority. No new credentials are needed.

Caller contract:

- Existing job must have only the necessary read access (`contents: read`,
  `actions: read`); deploy privileges remain in the existing separate deploy job.
- Invoke before building/testing or uploading any Pages artifact. Do not set
  continue-on-error on this composite action. The transfer's `transferred=true`
  output is emitted only after native upload success and a valid artifact ID.
- With no candidate, failed retrieval or rejected validation, `transferred=false`
  means the caller must perform the normal required verification/build/upload.
  After upload has started an ambiguous failure fails the job; never overwrite.
- A transferred artifact establishes the saved-output guarantee only. Any other
  required guarantee (e.g. fresh external dependencies/environment or independent
  native checks) still needs its own evidence and execution. Do not skip the
  entire verification job merely because transfer succeeds.
- Existing separate deployment job and its environment gate stay unchanged.
  Actual consumer activation and public deployment are separate acceptance gates.

First representative: ATF #222 producer and devflow #1121; current producer/host
approval and actual hosted cross-run transfer still require verification. The
existing exact-ref action package pattern is shared with `actions/reference-verify`;
this action does not introduce another source resolver or a second comparison
engine. Initial exact action ref is a bounded representative bootstrap, not
completion of the central automatic update requirement.
