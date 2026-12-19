# actions/sign-macos

Imports a signing identity into a temporary keychain, runs `codesign`, checks that the identity
signed, and optionally notarises (design §7). It covers a Developer ID certificate with
notarisation, and PlateVault's long-lived self-signed identity. It is PlateVault's
`macos-import-signing-identity.sh` and `macos-check-app-signature.sh`, moved into the action.

```yaml
sign-macos:
  runs-on: macos-latest  # GitHub-hosted, fixed here and never taken from plan
  environment: signing
  permissions:
    contents: read
  steps:
    - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
      with: {persist-credentials: false}
    - uses: astral-sh/setup-uv@36300bab3f61b84e19f32b6bd26b7897f3c7e951 # v10.4.2
    - uses: srobroek/ci-workflows/actions/sign-macos@<sha> # vX.Y.Z
      with:
        mode: developer-id
        team-id: ABCDE12345
        download-artifact: build-app-aarch64-apple-darwin
        upload-artifact: final-app-aarch64-apple-darwin
        paths: mytool
        certificate: ${{ secrets.APPLE_CERTIFICATE }}
        certificate-password: ${{ secrets.APPLE_CERTIFICATE_PASSWORD }}
        apple-id: ${{ secrets.APPLE_ID }}
        apple-password: ${{ secrets.APPLE_PASSWORD }}
        enabled: ${{ inputs.sign }}
        allow-unsigned: ${{ inputs.allow-unsigned }}
```

For the self-signed identity, set `mode: self-signed` and pass `self-signed-p12` and
`self-signed-p12-password` from secrets `MACOS_SELF_SIGNED_P12` and
`MACOS_SELF_SIGNED_P12_PASSWORD`. The runner needs Python 3.11 or later with PyYAML, uv or mise
(`ciwf-run`). The macOS image's python3 has no PyYAML, so run `setup-uv` or `setup-ci` first.

A bundle (`.app`) cannot go through `upload-artifact`: the upload keeps no file modes or symbolic
links, which breaks the signature. With `upload-artifact` set, a `dir` that holds any directory
fails. Leave `upload-artifact` empty and build the `.app` in the job. Sign it. Build the `.dmg` from
the signed app, then sign the `.dmg` in a second run of this action. Upload the package afterwards.
A `.dmg` must hold at least one `.app`, and each app inside must carry the imported identity.

A signed binary cannot go through `upload-artifact` either: the upload drops the executable bit.
With `upload-artifact` set, a `dir` that holds a file with an executable bit or a Mach-O header
fails. Leave `upload-artifact` empty instead. Package the signed file in a later step with a
mode-preserving archive (`tar -czf` or `ditto -c -k`), and upload that archive.

## Steps

0. `refuse a runner` fails before anything else unless the runner is GitHub-hosted. Signing jobs
   never run on the self-hosted pool; set `runs-on` in the caller.
1. The next step fails on any runner whose OS is not macOS.
2. `policy` behaves as in `sign-minisign`: a disabled signer on a stable tag of a component with
   `signing: required` fails, unless `allow-unsigned` is `true`. A disabled signer otherwise
   leaves `dir` as it is and sets `signed: false`.
   `download` and `refuse to upload a bundle` follow it; the second runs only when
   `upload-artifact` is set.
3. `import` decodes the p12 into a temporary keychain with a random password. It adds the
   keychain to the search list.
   - A self-signed identity is not trusted on the runner, and the action never changes trust
     settings: macOS asks for a password in a dialog first. It lists the identity without `-v`
     and signs with its SHA-1.
   - Every command has a 5-minute limit, so a prompt fails the step and does not hang the job.
   - **Positive identity check:** the job fails on an empty secret. It also fails when the
     import yields no identity or more than one. PlateVault's import script accepted absent
     secrets as ad-hoc signing. This action does not, while `enabled` is `true`.
   A Developer ID identity must be a `Developer ID Application:` certificate of `team-id`.
4. `codesign and verify` signs each path with `--force --options runtime` and `--timestamp`
   (`--timestamp=none` for a self-signed identity). A `.app` gets `--deep`, and a `.dmg` gets
   neither `--options` nor entitlements. Then
   it runs `codesign --verify --deep --strict`, refuses an ad-hoc signature, and requires the
   first `Authority` to be the imported identity. The signature's leaf certificate must have the
   imported identity's SHA-1. Developer ID signatures must also
   satisfy Apple's Developer ID requirement for `team-id`. For a `.dmg`, the action then attaches
   the image read-only and holds every `.app` inside to the same checks. An image built from an
   unsigned app fails: build the DMG from the signed app.
5. `notarise` runs when `notarize` resolves to true: `auto` means mode `developer-id`. It submits
   each path with `xcrun notarytool submit --wait`, fails unless Apple accepts it, and staples
   `.app` and `.dmg` files. A bare binary is notarised but cannot be stapled.
6. `delete the keychain` removes the keychain and the state directory, also when an earlier step
   failed.
7. `upload` stores `dir` as `upload-artifact` for 3 days, without `BUILD-SHA256SUMS`.

Use a hosted macOS runner. On a self-hosted Mac, the search list change would touch a machine
that outlives the job.

Not exercised: Developer ID signing and notarisation (no Apple account). The self-test signs a
binary with a throwaway self-signed identity, and checks that an empty p12 fails. A later job downloads the
uploaded binary and verifies it. A DMG built from a signed app signs. A DMG built from an unsigned
app fails, and so does an upload of a bundle.

## Interface

<!-- interface:begin -->
<!-- Generated by scripts/gen_docs.py from the action's inputs and outputs; do not edit. -->

#### Inputs

| Input | Type | Default | Description |
|---|---|---|---|
| `mode` | string | required | developer-id (Apple certificate, notarisation) or self-signed (a long-lived self-signed certificate). |
| `paths` | string | required | Newline or space separated .app, binary or .dmg paths inside dir. A .dmg must be built from an app that is already signed. |
| `dir` | string | `dist` | Directory holding the paths. |
| `entitlements` | string | `""` | Path of an entitlements plist applied to apps and binaries. Empty applies none. |
| `notarize` | string | `auto` | auto notarises a Developer ID signature only. true or false forces it; true needs mode developer-id. |
| `team-id` | string | `""` | The 10-character Apple team id. Required for mode developer-id; checked against the certificate and used for notarisation. |
| `certificate` | string | `""` | Base64 of the Developer ID .p12, from secret APPLE_CERTIFICATE of environment signing. |
| `certificate-password` | string | `""` | Password of that .p12, from secret APPLE_CERTIFICATE_PASSWORD of environment signing. |
| `apple-id` | string | `""` | Apple ID used for notarisation, from secret APPLE_ID of environment signing. |
| `apple-password` | string | `""` | App-specific password for notarisation, from secret APPLE_PASSWORD of environment signing. |
| `self-signed-p12` | string | `""` | Base64 of the self-signed .p12, from secret MACOS_SELF_SIGNED_P12 of environment signing. |
| `self-signed-p12-password` | string | `""` | Password of that .p12, from secret MACOS_SELF_SIGNED_P12_PASSWORD of environment signing. |
| `enabled` | string | `true` | false skips signing. A stable tag of a component with signing: required then fails unless allow-unsigned is true. |
| `allow-unsigned` | string | `false` | true lets a stable release of a component with signing: required ship unsigned when enabled is false. |
| `tag` | string | `${{ github.ref_name }}` | Tag being released. Read only when enabled is false, to tell a candidate from a stable release. |
| `families-file` | string | `.github/release-families.yml` | Path of release-families.yml. Read only when enabled is false. |
| `download-artifact` | string | `""` | Name of the artifact to download into dir first, for example build-rust-<target>. Empty uses the files already in dir. |
| `upload-artifact` | string | `""` | Name to upload dir as, for example final-<component>-<target>. Empty uploads nothing. Only a flat dir of plain files is uploaded. A subdirectory or an executable file is refused. |

#### Outputs

| Output | Description |
|---|---|
| `signed` | true when the paths were signed, false when the signer was disabled and the release may ship unsigned. |
| `identity` | Name of the code signing identity that signed the paths. Empty when the signer was disabled. |

<!-- interface:end -->
