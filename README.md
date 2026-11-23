# vmfleet

A small CLI for a **local libvirt/qcow2 VM fleet**.

Keep a family of machines as **bases**, **clones**, **names**, and **notes**. New VMs are copy-on-write disks from a base. A clone that turns out well can be **promoted** into the next base generation. Add flags and workflows as you use it.

Current program: **0.9.16** (`vmfleet.py`). Python 3, standard library only. New VMs default to **16384 MiB (16 GiB)** of memory. Pass `--memory-mib` to override. A profile that already records more than 16 GiB keeps that size. Existing VMs are not resized.

This is not a cloud orchestrator, not a multi-host cluster manager, and not a replacement for virt-manager.

## Mental model

| Thing | Meaning |
|---|---|
| **Profile** | One VM family (hardware defaults, image/xml dirs, base generations). |
| **Base** | A generation of backing disk + libvirt XML template. Treat it as immutable policy. |
| **current_base** | Default base for new clones. |
| **Clone** | A COW qcow2 guest + domain name + optional note. |
| **Promote** | Flatten a clone into a new base generation, with a note. |
| **ISO init** | Boot an installer ISO, then `finalize-init` to make that disk the profile's first base. |

Copy-on-write is used when it is the cheap option (`qemu-img` backing files). Bases are **not** chmod read-only by default: QEMU often needs write/open locks on backing files. vmfleet records the policy in JSON; `--chmod-readonly-base` / `--immutable-base` are opt-in.

## Layout

```text
~/.config/vmfleet/profiles/<profile>.json   # family + bases
~/.config/vmfleet/templates/                # stored libvirt XML snapshots
~/.local/state/vmfleet/state.json           # clone history, notes
```

Override with `VMFLEET_CONFIG_DIR` and `VMFLEET_STATE_DIR`.

Default disk/XML dirs for a new profile:

- images: `/var/lib/libvirt/images`
- xml: `/etc/libvirt/qemu`
- network: `default`

## Requirements

On the libvirt host:

- Python 3
- `virsh`, `qemu-img`
- `wget` to fetch missing installer ISOs (`debian-13.iso`, `ubuntu.iso`, `xubuntu.iso`, or an official `ubuntu`/`xubuntu-VERSION-*-amd64.iso`)
- `libguestfs-tools` (`virt-customize`, guestfish) for guest-customize and clone provisioning

```bash
sudo apt update
sudo apt install -y libguestfs-tools
```

## Typical flow

Examples are **one line** so zsh paste works. Trailing spaces after `\` make zsh treat the next line as a new command.

If you do not already have a base image, start with **New family from an installer ISO**. The bundled `lab` profile is a q35/UEFI hardware skeleton (no disk); `iso-init` installs it into `~/.config/vmfleet` when it is missing.

### 1. Register an existing image as a profile

```bash
./vmfleet.py init lab --base-image /var/lib/libvirt/images/lab-base.qcow2 --template-xml /etc/libvirt/qemu/lab.xml --name-prefix lab --memory-mib 16384 --vcpus 2
```

### 2. Clone from the current base

```bash
./vmfleet.py clone lab --name lab-scratch --note "try the new kernel" --define --start --reset-machine-id --hostname lab-scratch
```

`--define` / `--start` talk to libvirt. If `/var/lib/libvirt/images` or `/etc/libvirt/qemu` is not writable, vmfleet turns on `sudo` itself. ISOs under `$HOME` are copied into `/var/lib/libvirt/images` so qemu can open them.

### 3. Look around

```bash
./vmfleet.py profiles
./vmfleet.py bases lab
./vmfleet.py clones lab
./vmfleet.py history lab -v
./vmfleet.py doctor lab
./vmfleet.py show lab
```

### 4. Notes

```bash
./vmfleet.py note-clone lab --name lab-scratch --edit-note
```

Promote notes work the same way (`--note`, `--note-file`, `--edit-note`).

### 5. Promote a good clone to a new base

```bash
./vmfleet.py promote lab --clone lab-scratch --id 20260922-kernel --make-current --edit-note
```

Then `set-current` if you need to point `current_base` at some other generation.

### 6. New family from an installer ISO

```bash
./vmfleet.py iso-init sid --define --start

# install the OS in the VM, shut it down, then:
./vmfleet.py finalize-init sid
```

- `--template-profile lab` uses `examples/lab.json` + `examples/lab-template.xml` if `~/.config/vmfleet/profiles/lab.json` does not exist yet.
- `/isos` and `./isos` are treated as `~/isos` so the download never tries to write `/isos`.
- If `~/isos/debian-13.iso` is missing, vmfleet `wget`s the current Debian 13 amd64 netinst from cdimage.debian.org into that path.
- Ubuntu/Xubuntu aliases: `~/isos/ubuntu.iso`, `~/isos/ubuntu-server.iso`, `~/isos/xubuntu.iso` (current 26.04.x desktop/server/Xubuntu). Official names like `xubuntu-26.04.1-desktop-amd64.iso` are fetched from cdimage/releases when missing.

Xubuntu example (defaults: `--template-profile lab`, `--iso ~/isos/xubuntu.iso`):

```bash
./vmfleet.py iso-init xubuntu --define --start --force
```

`iso` (without `iso-init`) boots an installer using an *existing* profile's hardware template and does not create a new family.

## Provisioning

`clone` and `guest-customize` can offline-edit a stopped disk before first boot.

Useful flags:

- `--sync-netplan-mac` — write guest netplan to the clone's MAC (`enp1s0` / `/etc/netplan/00-installer-config.yaml` by default)
- `--reset-machine-id` — unique DHCP/client identity
- `--hostname NAME`
- `--enable-serial-console` — `virsh console` via ttyS0
- `--sudoers-nopasswd USER`
- `--write-file GUEST_PATH=HOST_FILE` / `--write-text GUEST_PATH=TEXT`
- `--provision vmfleet.ini` plus `--install-packages`, `--install-configs`, `--install-extras`, `--openclaw-extras`, `--make-default-shell-zsh`. `firefox` comes from Mozilla's `.deb` repo (not the Ubuntu snap stub). `gh` comes from cli.github.com.
- `--openclaw-extras` copies host `~/.config/openclaw` into the guest, requires `github_token`, installs nvm/Node 26/`openclaw@latest`, and runs `gh auth login --with-token` when `gh` was installed.

See `vmfleet.ini` for a recipe skeleton. Set `[guest] user` to the Linux account *inside the guest* (not the host). The example uses `debian`; Xubuntu images often have `candr` or `ubuntu`. `{user}` and `{home}` expand from that section. If that account is missing, vmfleet reads the image passwd and uses `--guest-user`, `--sudoers-nopasswd`, or the only uid>=1000 login. Host paths like `~/.vimrc` are relative to whoever runs vmfleet. Host `~/.gitconfig` is always copied when it exists. Guest `~/.cache` is created at mode 0700 so zsh/compaudit does not complain.

`--install-extras` runs arbitrary commands from `[extras]` and copies plugins/dotfiles. Read the recipe before using it.

## Commands

| Command | Purpose |
|---|---|
| `profiles` | list profiles |
| `init` | create a profile from an existing base image + XML |
| `add-base` | register another base generation |
| `set-current` | default base for new clones |
| `bases` | list generations |
| `lock-base` / `unlock-base` | opt-in filesystem read-only / emergency undo |
| `clone` | COW clone from current or `--base` |
| `iso` | installer VM using an existing profile |
| `iso-init` / `finalize-init` | new profile from an installer ISO |
| `guest-customize` | offline-edit a stopped clone |
| `record-clone` | adopt an existing domain into state |
| `fix-uefi` | install EFI fallback loader |
| `delete-base` / `delete-clone` | remove a generation or clone (`--yes` required to delete) |
| `note-clone` | set / edit / clear a clone note |
| `clones` / `history` | inventory and promotion log |
| `promote` | flatten clone → new base |
| `set-template` | store XML snapshot(s) for bases |
| `doctor` | path / lock checks |
| `reset-profile` | drop vmfleet bookkeeping only (does not delete VMs or images) |
| `show` | dump profile JSON |

`./vmfleet.py <command> --help` is the full flag list.

## What vmfleet does not do

- Manage more than one hypervisor host
- Start or inspect VMs without libvirt on *this* machine
- Keep your old dated `vmfleet-0.*.py` copies as the development model — git is the history now
