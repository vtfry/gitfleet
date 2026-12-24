# Security Policy

## Supported Versions

Only the latest release of `gitfleet` is actively supported with security updates.

## Release Verification

Starting with `v0.4.0`, all release tags and subsequent commits are cryptographically signed with an SSH signing key:

- **Key Fingerprint (SHA256):** `SHA256:+IzmhL9nbvLhRxUOFjIpdjgcbS7YFZU/aou++uQlOsg`

To verify a release tag locally, import the signing key into an `allowed_signers` file and run:

```sh
git -c gpg.ssh.allowedSignersFile=allowed_signers tag -v v0.4.0
```

## Reporting a Vulnerability

Please report security issues privately via GitHub Security Advisories rather than opening a public issue.
