# netboot.xyz

LAN PXE server. The UDM SE stays the only DHCP server and points clients at
`10.20.67.28` (TFTP UDP 69, HTTP TCP 8080). Boot delivery needs no login and
does not depend on Authentik.

## Management UI

- URL: `https://netboot.homelab0.org`, on the `envoy-internal` gateway only
  (internal DNS and the gateway's TLS certificate; no Cloudflare record, no
  external route).
- Access: Authentik forward auth (`securitypolicy.yaml`, `failOpen: false`)
  on every path, including Socket.IO (`/socket.io/`), which carries the
  dashboard, menu editor and asset downloads. Only members of
  `authentik Admins` pass (`app-netbootxyz` in the Authentik blueprints).
  Everyone else is sent to sign-in or denied. Only an interactive browser
  session opens the editor. The Authentik outpost would accept app passwords
  and API tokens sent in an `Authorization` header even with header
  authentication off, so the gateway answers 403 to any request on this
  hostname that carries `Authorization` (the `deny-authorization` rules in
  `httproute.yaml`), and forward auth never sees it.
- The Socket.IO WebSocket upgrade is accepted only from
  `https://netboot.homelab0.org` (exact `Origin` match in `httproute.yaml`);
  an upgrade from any other origin, or with none, gets a gateway 500, so a
  page on another `homelab0.org` host cannot drive the editor with an admin's
  session.
- `/outpost.goauthentik.io/` on the same hostname is the Authentik
  login/callback route. It reaches Authentik only, never the pod.
- The pod's editor port 3000 accepts traffic from the `envoy-internal`
  gateway pods only (`networkpolicy.yaml`). It is not on the load balancer.
- If Authentik is down, the UI is unavailable; PXE boot keeps working.
- An open editor tab keeps its authenticated WebSocket until the tab closes,
  so removing someone from `authentik Admins` takes full effect on their next
  connection.
- Break-glass access without Authentik, for cluster admins only:
  `kubectl -n network port-forward svc/netbootxyz-admin 3000:3000`.

Homepage shows a netboot.xyz card in the Network section. It links to the
protected hostname and reads pod state, CPU and memory from the Kubernetes
API. Homepage never calls the editor; netboot.xyz has no Homepage widget.

## Menus: what is Git-managed and what the UI may change

- Git-managed, restored on every start: `custom/custom.ipxe` (the Talos entry)
  and `local-vars.ipxe`, from `app/configmap.yaml`. `entrypoint.sh` installs
  them read-only (mode 0444, owner `nbxyz`), so the UI cannot save these two
  files: change Talos in Git. Readiness still requires the served copies to
  equal the ConfigMap.
- If a UI-local override named `local-vars.ipxe` exists under
  `/config/menus/local`, the UI's save step fails on it, and on every later
  save, until you remove it with Revert in the UI. Boot delivery is not
  affected.
- The UI's menu-version upgrade changes `/config/menuversion.txt`, which
  makes the pod unready (PXE stops) until the next restart refetches the
  pinned `MENU_VERSION`. Do not use it; bump the version in Git.
- UI-local overrides: other menu edits saved by the UI live under
  `/config/menus/local` on the `netbootxyz-config` volume. They survive
  restarts and menu-version upgrades (`entrypoint.sh` keeps `local/` and the
  Secure Boot files when it refetches a release). They are not in Git, so
  record any you rely on here or in the runbook.

## Opt-in UEFI Secure Boot (x86-64)

Keep the UDM SE boot filename `netboot.xyz.efi` on every provisioning
network. The separate filename `secure-lan/shimx64.efi` is for a pilot
on an isolated network. No DHCP changes are made by this deployment.

The [signed iPXE release](https://ipxe.org/secboot) supplies the Microsoft-signed
shim and its matching `ipxe.efi`. Shim fetches its sibling iPXE image, which
reads the adjacent `autoexec.ipxe`. Our script loads the same local variables
and menu as ordinary PXE. The upstream `secureboot-x86_64/` directory keeps
its own public-menu script. No signing keys belong on the PXE server.

Secure Boot checks EFI executables. DHCP, TFTP and the menu scripts still
require a trusted network. Reaching the menu does not establish that any
given payload will boot. The current Memtest86+ 8.00 asset is unsigned.
The existing Talos entries are unchanged and do not provide a signed UKI.

1. Schedule the ConfigMap rollout outside PXE installs. The single pod
   restarts and briefly interrupts boot delivery. Check the existing
   `scripts/netboot/netboot_probe.py` first and again after rollout.
2. Check the new files independently. Readiness deliberately covers the
   ordinary path even if optional staging fails. From the pilot network,
   download all three files into an empty temporary directory and compare
   the hashes against `stage-secure-lan.sh` and the script against
   `secure-lan.ipxe` with the deployed menu version substituted.

   ```sh
   for file in shimx64.efi ipxe.efi autoexec.ipxe; do
     curl --fail --max-time 15 -o "$file" "tftp://10.20.67.28/secure-lan/$file" || exit 1
   done
   sha256sum shimx64.efi ipxe.efi
   cat autoexec.ipxe
   ```

3. Only on the isolated x86-64 pilot network, keep next-server
   `10.20.67.28` and set DHCP option 67 to `secure-lan/shimx64.efi`.
   Check that a disposable UEFI VM with Secure Boot enforcing rejects the
   ordinary loader and accepts the signed one. Open **Custom URL Menu**,
   verify **Back** is selected, then exit without booting Talos. Repeat
   with ordinary PXE and Secure Boot off in a separate VM.
4. To roll back, restore the pilot's previous DHCP filename first. If
   reverting the deployment, remove only the generated
   `/config/menus/secure-lan/` directory from the PVC after rollback.
   Reverting Git alone can leave these files on disk.

When updating `IPXE_SB_VERSION`, check the
[release archive](https://github.com/ipxe/ipxe/releases) digest, then update
the staging version and both SHA-256 pins from `ipxeboot/x86_64-sb/` in
`ipxeboot.tar.gz`. Repeat the VM checks. A missing or corrupt pair leaves
the pilot path unavailable. Check the pod log and cached files in
`/config/menus/remote/secureboot-x86_64/` before a retry.

## Temporary AMD cutover fallback

The fallback refuses to start when the menu's Talos version differs from
v1.14.5. While the versions differ, use the Image Factory entry.

If the Image Factory download times out, choose **Talos v1.14.5 AMD - LAN
fallback** in the Custom URL Menu. On startup netboot.xyz stages the pinned
kernel and initramfs in `/assets/talos-amd-1.14.5-cutover` and publishes the
directory after both checksums pass. Nginx serves `/assets` as the document
root on port 8080. Before serving files, startup verifies
any retained copy and moves a rejected copy into a root-only quarantine.
The Image Factory entry stays available during staging. The LAN entry also
boots without a machine config. Remove the fallback in Git after commissioning
and clean up its asset and quarantine directories, since the PVC retains them.

## Storage

| Volume | Claim | Size | Holds |
|---|---|---|---|
| `/config` | `netbootxyz-config` | 2Gi | menus, loaders, web-app settings |
| `/assets` | `netbootxyz-assets` | 50Gi | installer images downloaded in the UI |

Both use `ceph-block-retain` and carry `kustomize.toolkit.fluxcd.io/prune:
disabled`: a restart, removing the app from Git or a bad commit does not
delete them. Remove an installer from the UI when it is no longer needed;
nothing prunes stored assets automatically. nginx serves `/assets` on the boot
port, so downloaded installers are reachable by any LAN host or pod without
login.

The UI builds every installer download URL on `github.com` (the host is fixed
in the web app, not taken from the browser) and writes the file straight to
its final name. If the pod stops during a download, a
partial file can remain; delete it in the UI and download it again.

The first rollout with the asset volume replaces an `emptyDir`. Check
`/assets` in the running pod first and copy out anything present before the
pod is replaced; at planning time it was empty.
