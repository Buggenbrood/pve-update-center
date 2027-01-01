# PVE Update-Center

Manage Linux package upgrades and application updates from a dedicated, unprivileged Debian LXC. The dashboard connects directly to target containers over SSH, including across Proxmox nodes. It needs no Proxmox API token, host daemon or nested Docker engine. The dashboard and setup guide are in English.

## Choose an update method

| Dashboard option | What runs on the target |
| --- | --- |
| APT | Refresh Debian package indexes and upgrade packages |
| Docker Compose | Pull images and recreate changed services in selected projects |
| APT + Docker Compose | Run APT first, then Compose only if APT succeeds |
| Community Scripts | Upgrade target packages with APT when available, then run `/usr/bin/update` with `PHS_SILENT=1` |
| Custom command | Execute a custom non-interactive command |

The combined option upgrades the target LXC that hosts Docker. It does not upgrade the Proxmox hypervisor. For separate schedules and logs, create two services with different names and the same SSH target.

## Install a new management LXC

Run this as root in the **Proxmox node shell**. Each invocation creates a new container. For an existing installation, see [updating the dashboard](#updating-the-dashboard).

```bash
(set -e; command -v git >/dev/null || { apt-get update && apt-get install -y git ca-certificates; }; d=$(mktemp -d); trap 'rm -rf "$d"' EXIT; git clone --depth 1 -b main https://github.com/Buggenbrood/pve-update-center.git "$d"; bash "$d/create-lxc.sh")
```

The wizard installs Git and CA certificates if Git is missing, downloads the public main branch and asks for a free CT ID, hostname, container storage, template storage and Linux bridge. Choose a static IPv4 address with gateway or reserve a DHCP lease. Both the node and the container need DNS and internet access.

Confirm the configuration and enter the new container's root password twice (at least 12 characters). The wizard provisions Debian 12 amd64 with one CPU core, 1 GiB RAM, 512 MiB swap, 8 GiB storage and automatic startup. It transfers the application files without Git credentials. Root SSH login is not required.

If setup fails after creation, the container is retained. Use `pct enter CTID` on the node. Once the files have been transferred, retry with `bash /root/pve-update-setup/install.sh` inside the container, or use the following installer.

## Install in an existing management LXC

Run as root **inside a dedicated Debian 12 or 13 LXC** with systemd. TCP port 8787 must be free or used by an existing installation.

```bash
(set -e; apt-get update; apt-get install -y git ca-certificates; d=$(mktemp -d); trap 'rm -rf "$d"' EXIT; git clone --depth 1 -b main https://github.com/Buggenbrood/pve-update-center.git "$d"; bash "$d/install.sh")
```

Choose the local IPv4 address and confirm. The installer installs dependencies, runs tests, creates a service account, SSH key pair and HTTPS certificate, then starts the systemd service. Keep the printed password and certificate fingerprint. Open the displayed HTTPS URL, verify the self-signed certificate fingerprint and sign in as `admin`. Restrict TCP 8787 to your management network. Do not expose it publicly.

The dashboard password is separate from the Linux root password. Root can recover it from `/etc/pve-update-center.env`. Sessions use cookies and end after eight hours, logout or a service restart. To set a console password on an older deployment, run `pct enter CTID` on the node, then `passwd root` in the container.

## Connect a target LXC

Open **Guide** in the dashboard. Orange steps run on the target and blue steps on the management LXC. Click a code block to copy a single line into Bash, even if it wraps on screen.

1. Start the target, install an SSH server and create a dedicated `updates` account. Allow SSH from the management LXC.
2. Copy the public key from `/etc/pve-update-center/id_ed25519.pub` on the management LXC to the target account's `~/.ssh/authorized_keys`. Keep the private key on the management LXC.
3. Read `/etc/ssh/ssh_host_ed25519_key.pub` through the trusted target console. In step 5 enter the target IP and port. Use the generated command on the management LXC to add the verified key to `/etc/pve-update-center/known_hosts`. For a nonstandard port the host field looks like `[192.168.1.101]:2222`.
4. Select **Add service**, enter a unique name, CT ID, SSH destination such as `updates@192.168.1.101` and port. Only the SSH destination and port determine where commands run. The CT ID is a label.
5. Choose **Custom command**, enter `id && hostname`, set the interval to 0 and save. Click **Run now** and check **Logs** for the expected user, hostname and exit code 0.
6. Back up the target. In step 7 of the guide, run the relevant setup block as root on the target. Each block grants the `updates` user passwordless sudo for one fixed helper without arguments. Select the corresponding method under **Edit** and test manually before enabling a schedule.

## Docker Compose updates

For an existing dashboard, install the latest application update first. Use an existing Linux Docker host with Bash, Docker Engine and a recent Compose v2 plugin supporting `up --wait --wait-timeout`. The built-in setup targets Debian-based LXCs. Docker runs on the target only.

1. Run the **Docker Compose** block from step 7 on the target. For **APT + Docker Compose**, also run the APT block. No membership in the Docker group is required for the SSH user.
2. As root, edit `/etc/pve-center-compose.list`. Enter one absolute project directory per line. Only list trusted, administrator-controlled projects. Protect the directories, Compose files, environment files and scripts from writes by the SSH user. Compose runs as root and can control the Docker host.
3. Confirm that `docker compose ps` in each directory as root shows the intended project. Use the same project name, configuration and registry credentials as the original deployment. Avoid stacks that require additional CLI flags, custom profiles or multiple manually selected Compose files.
4. Save the Docker method on the dashboard and run it manually. Review the log and verify application health before scheduling.

Example project entry:

```text
/opt/stacks/cloud
```

The helper processes projects in order. It selects running services defined in the current configuration, pulls their configured images, then runs `docker compose up -d --wait --wait-timeout 180 --no-deps --no-build` for those services. It skips inactive projects and fails if none are active. A failed project stops the run. There is no automatic rollback of target updates. Without a health check, Compose only checks that a container is running.

Use registry-backed images. A pinned digest stays pinned and a fixed version tag does not advance to a new version tag. Standalone `docker run` containers, Swarm and local image builds require a separate deployment workflow.

### Cleanup policy

Compose replaces changed containers. After a successful start, the helper also removes previously exited containers when the same Compose service and replica number now runs a different image ID. This includes manually stopped older copies. Their writable layers are lost. One-off jobs and scaled-down replicas without a running replacement are excluded. The helper checks images from previously running containers and these obsolete copies. It attempts to remove only dangling images with no remaining container references, without forcing removal or pruning parent images. It never runs a global prune or requests volume deletion.

To also remove containers for services deleted from a project definition, explicitly opt in for that project:

```text
remove-orphans /opt/stacks/cloud
```

Use this only when the Compose configuration describes the complete project. Compose can remove orphan containers during deployment, before the health check completes. Files stored in a removed container's writable layer are lost. Keep persistent data in backed-up volumes or bind mounts. See [Compose up](https://docs.docker.com/reference/cli/docker/compose/up/) and [image removal](https://docs.docker.com/reference/cli/docker/image/rm/).

## APT and Community Scripts

APT uses `sudo -n /usr/local/sbin/pve-center-upgrade`. Running APT directly as an unprivileged user will fail with a permission error. Do not delete APT lock files.

**Existing installations:** After updating the dashboard, rerun the Community Scripts block in step 7 as root on each target using the `updates` account. Older helpers only update the application. Remove redundant APT schedules if appropriate.

The exact command `update` selects Community Scripts. On targets with `/usr/bin/apt-get`, it runs `apt-get update` and `apt-get -y upgrade` first. An APT failure stops the job. Without APT, the log reports the skipped package upgrade and the application update continues. This affects the target LXC only. The Proxmox node is unchanged.

The target needs an executable `/usr/bin/update`. The dashboard uses `sudo -n /usr/local/sbin/pve-center-community` or runs the updater directly for an existing root SSH account. As in the [upstream updater](https://github.com/community-scripts/ProxmoxVE/blob/main/tools/pve/update-apps.sh), unattended mode sets `PHS_SILENT=1`. Only use trusted scripts. They can download code as root, and some still require interactive input.

## Scheduling and logs

An interval of 0 disables automatic runs. Saving an interval of 24 schedules the first run 24 hours later. Manual runs do not shift the next scheduled time. Overdue runs are queued once. Jobs execute sequentially and retain their original SSH destination, port and command. The scheduler does not start stopped LXCs.

The last successful run means exit code 0, even when no new version was available. Times use the management LXC's time zone. SSH times out after one hour. After interruption or timeout, check the target for surviving processes before retrying.

Commands and combined output are stored in plaintext in `/var/lib/pve-update-center/center.sqlite`. Avoid secrets and excessive output. Logs are buffered in memory until completion and have no automatic retention limit. Monitor disk usage and restrict dashboard access to trusted administrators.

## Updating the dashboard

Select **System → Check for updates**, review the offered commit and choose **Install update**. The separate updater checks main again, tests the downloaded application without root privileges and switches versions when no target job is running. Sign in again after restart. A failed HTTPS startup check triggers a switch back to the previous application files. This is not a database backup.

Self-update covers the application, CSS, application tests and README. For system dependencies, systemd units, the updater itself and certificate renewal, rerun the existing-LXC installer after jobs finish. It preserves credentials, keys and the database. It renews the one-year certificate when fewer than 30 days remain or the IP changes. Older token-based installations should rerun the installer once. The public updater ignores `/etc/pve-update-center/github.token`.

For migration from the original node service, stop and disable it first. Back up the stopped SQLite database and any sidecar files. Copy them to the management LXC state directory before first start and assign ownership to `pve-update`. Migration pauses schedules and cancels pending jobs. Configure and test SSH targets before restoring schedules.

## Diagnostics and tests

Use `journalctl -u pve-update-center` for application logs and `journalctl -u pve-center-updater` for update failures. Previous application releases remain under `/opt/pve-update-center/release-*`.

Run `python3 -m unittest -v` and `bash test-host.sh` from the repository. The tests simulate SSH, Docker and Proxmox operations.
