# Pinned public client packages

The unchanged route-provider-client 1.0.0 wheel comes from the upstream v1.0.0 release:
https://github.com/bezvozni/route-provider/releases/tag/v1.0.0 . Its SHA256 stays in
`ci/requirements-provider.txt`.

The problem-solvers 0.1.0 wheel comes from Linux CI of commit
11d1e3422482bc45e5b75226df727e13e8ebfc41 in bezvozni/problem-solvers, run 53143297137,
artifact `wheel-ubuntu-latest`:
https://github.com/bezvozni/problem-solvers/actions/runs/53143297137 .
SHA256: 28686ec45c63ac232ea97dbcaf27d4546b078544c3dc5b6cd29577f80fbaa2f3 .
Both wheels retain their own MIT notices. No credentials or runtime state are included.

Restore the exact artifact from its tagged release or retained CI artifact and verify
SHA256 before installation. Access to the upstream repository may be required. CI
artifacts expire; this vendored wheel preserves the tested bytes for offline builds.
Windows and Linux wheels contain identical runtime code; package metadata line endings
and ZIP permission attributes differ, so this pin deliberately uses Linux CI bytes.
