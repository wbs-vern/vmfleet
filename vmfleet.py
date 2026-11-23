#!/usr/bin/env python3
"""
vmfleet.py - tiny libvirt/qcow2 VM fleet helper.

Design:
  * One JSON profile per VM family in ~/.config/vmfleet/profiles/<profile>.json
  * Base images are treated as immutable generations.
  * Base images can be locked read-only so clones cannot accidentally mutate them.
  * current_base points at the default base generation for new clones.
  * Clone history is recorded in ~/.local/state/vmfleet/state.json

No Python dependencies beyond the standard library.
"""

from __future__ import annotations

import argparse
import configparser
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import tarfile
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


CONFIG_DIR = Path(os.environ.get("VMFLEET_CONFIG_DIR", "~/.config/vmfleet")).expanduser()
STATE_DIR = Path(os.environ.get("VMFLEET_STATE_DIR", "~/.local/state/vmfleet")).expanduser()
PROFILES_DIR = CONFIG_DIR / "profiles"
TEMPLATES_DIR = CONFIG_DIR / "templates"
STATE_FILE = STATE_DIR / "state.json"
BUNDLED_EXAMPLES_DIR = Path(__file__).resolve().parent / "examples"
DEBIAN_CD_BASE = "https://cdimage.debian.org/debian-cd/current/amd64/iso-cd/"
DEBIAN_13_ISO_NAME = "debian-13.iso"
DEBIAN_13_NETINST_RE = re.compile(r"^debian-13\.\d+(?:\.\d+)?-amd64-netinst\.iso$")
UBUNTU_FAMILY_ISO_RE = re.compile(
    r"^(?P<flavor>ubuntu|xubuntu)-(?P<ver>\d+\.\d+(?:\.\d+)?)-"
    r"(?P<kind>desktop|minimal|live-server)-(?P<arch>amd64)\.iso$"
)
UBUNTU_RELEASE_CANDIDATES = ("26.04.1", "26.04", "24.04.5", "24.04")
DEFAULT_ISO_DIR = Path.home() / "isos"
PROFILE_ISO_ALIASES = {
    "xubuntu": "xubuntu.iso",
    "ubuntu": "ubuntu.iso",
    "ubuntu-server": "ubuntu-server.iso",
    "debian": "debian-13.iso",
    "sid": "debian-13.iso",
}
ISO_FETCH_HELP = (
    "path to installer ISO; /isos and ./isos map to ~/isos; if missing, wget "
    "debian-13.iso, ubuntu.iso, xubuntu.iso, ubuntu-server.iso, or an official "
    "ubuntu/xubuntu-VERSION-*-amd64.iso"
)
VERSION = "0.9.16"
# 16 GiB. New guests used to inherit 4096 MiB from the lab profile; that is too small.
DEFAULT_MEMORY_MIB = 16 * 1024
NVM_INSTALL_VERSION = "v0.41.0"
NVM_NODE_VERSION = "26"
DEFAULT_OPENCLAW_CONFIG_DIR = Path.home() / ".config/openclaw"
DEFAULT_OPENCLAW_GITHUB_TOKEN = DEFAULT_OPENCLAW_CONFIG_DIR / "github_token"


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def resolve_new_vm_memory_mib(explicit: int | None, profile_memory: int | None) -> int:
    """Memory for a VM created now, in MiB.

    ``--memory-mib`` wins, including sizes under 16 GiB. Otherwise new VMs
    are 16 GiB. A profile that already records more than that keeps the
    larger size. The old 4 GiB profile value does not.
    """
    if explicit is not None:
        if explicit <= 0:
            die("--memory-mib must be a positive number of MiB")
        return int(explicit)
    if profile_memory is not None and int(profile_memory) > DEFAULT_MEMORY_MIB:
        return int(profile_memory)
    if profile_memory is not None and int(profile_memory) != DEFAULT_MEMORY_MIB:
        print(
            f"note: new VM memory is {DEFAULT_MEMORY_MIB} MiB (16 GiB default); "
            f"profile memory_mib {int(profile_memory)} is lower. "
            "Pass --memory-mib to override."
        )
    return DEFAULT_MEMORY_MIB


def die(msg: str, code: int = 1) -> None:
    print(f"error: {msg}", file=sys.stderr)
    raise SystemExit(code)


def ensure_dirs() -> None:
    PROFILES_DIR.mkdir(parents=True, exist_ok=True)
    TEMPLATES_DIR.mkdir(parents=True, exist_ok=True)
    STATE_DIR.mkdir(parents=True, exist_ok=True)


def profile_file(profile: str) -> Path:
    return PROFILES_DIR / f"{profile}.json"


def load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def save_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, sort_keys=True)
        f.write("\n")
    tmp.replace(path)


def load_profile(profile: str) -> dict[str, Any]:
    path = profile_file(profile)
    if not path.exists():
        die(f"profile not found: {profile} ({path})")
    return load_json(path, {})


def save_profile(profile: str, data: dict[str, Any]) -> None:
    save_json(profile_file(profile), data)


def load_state() -> dict[str, Any]:
    return load_json(STATE_FILE, {"profiles": {}, "clones": []})


def save_state(state: dict[str, Any]) -> None:
    save_json(STATE_FILE, state)


def clone_record_key(rec: dict[str, Any]) -> tuple[str, str]:
    return (str(rec.get("profile", "")), str(rec.get("name", "")))


def upsert_clone_record(state: dict[str, Any], rec: dict[str, Any], *, replace: bool = True) -> None:
    """Insert or update a clone/install record by (profile, name).

    vmfleet writes records as soon as the disk/XML exists, then updates them
    after virsh define/start. This prevents a successful partial setup from
    disappearing from `vmfleet clones` just because a later step failed.
    """
    clones = state.setdefault("clones", [])
    key = clone_record_key(rec)
    for i, old in enumerate(clones):
        if clone_record_key(old) == key:
            if not replace:
                die(f"clone record already exists for profile/name: {key[0]}/{key[1]}")
            merged = dict(old)
            merged.update(rec)
            clones[i] = merged
            return
    clones.append(rec)


def virsh_domain_info(name: str, *, sudo: bool = False) -> tuple[bool, str]:
    """Return (defined, state) for a libvirt domain if virsh can see it."""
    full = sudo_prefix(sudo) + ["virsh", "domstate", name]
    try:
        out = subprocess.check_output(full, text=True, stderr=subprocess.DEVNULL).strip()
        return True, out
    except Exception:
        return False, ""


def libvirt_network_info(name: str, *, sudo: bool = False) -> dict[str, str]:
    full = sudo_prefix(sudo) + ["virsh", "net-info", name]
    try:
        out = subprocess.check_output(full, text=True, stderr=subprocess.STDOUT)
    except Exception:
        return {}
    info: dict[str, str] = {}
    for line in out.splitlines():
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        info[key.strip().lower()] = value.strip()
    return info


def ensure_libvirt_network(name: str | None, *, sudo: bool, dry_run: bool) -> None:
    """Start (and autostart) a libvirt network so installer VMs can boot."""
    if not name:
        return
    info = libvirt_network_info(name, sudo=sudo)
    if not info:
        die(
            f"libvirt network {name!r} does not exist (virsh net-info failed).\n"
            "Create it, start it, or pass --network with an active network."
        )
    active = info.get("active", "").lower() in {"yes", "true"}
    autostart = info.get("autostart", "").lower() in {"yes", "true"}
    if not active:
        print(f"note: starting libvirt network {name!r}")
        run(["virsh", "net-start", name], sudo=sudo, dry_run=dry_run)
    if not autostart:
        print(f"note: enabling autostart for libvirt network {name!r}")
        run(["virsh", "net-autostart", name], sudo=sudo, dry_run=dry_run)


def abspath(path: str | Path) -> str:
    return str(Path(path).expanduser().resolve())


def require_existing_file(path: str | Path, label: str) -> str:
    p = Path(path).expanduser()
    if not p.exists():
        die(f"{label} does not exist: {p}")
    if not p.is_file():
        die(f"{label} is not a regular file: {p}")
    return str(p.resolve())


def bundled_profile_files(profile: str) -> tuple[Path, Path] | None:
    example_json = BUNDLED_EXAMPLES_DIR / f"{profile}.json"
    example_xml = BUNDLED_EXAMPLES_DIR / f"{profile}-template.xml"
    if example_json.is_file() and example_xml.is_file():
        return example_json, example_xml
    return None


def install_bundled_profile(profile: str) -> dict[str, Any]:
    """Install examples/<profile>.json plus its hardware XML into the config dir."""
    files = bundled_profile_files(profile)
    if not files:
        die(f"profile not found: {profile} ({profile_file(profile)})")
    example_json, example_xml = files
    ensure_dirs()
    data = load_json(example_json, {})
    if not isinstance(data, dict) or not data:
        die(f"bundled profile is empty or invalid: {example_json}")
    data["profile"] = profile
    data["created_at"] = now_iso()
    bases = data.setdefault("bases", {})
    current = data.get("current_base")
    if not current or current not in bases:
        die(f"bundled profile {profile!r} has no usable current_base")
    stored = store_template_xml(
        profile=profile,
        base_id=str(current),
        template_xml=example_xml,
    )
    bases[current]["template_xml"] = stored
    bases[current]["source_template_xml"] = str(example_xml.resolve())
    save_profile(profile, data)
    print(f"installed bundled profile {profile!r}: {profile_file(profile)}")
    print(f"hardware template: {stored}")
    return data


def load_template_profile(profile: str) -> dict[str, Any]:
    """Load a profile used as an iso-init hardware donor.

    If the profile is missing but a bundled example exists (currently `lab`),
    install that example into ~/.config/vmfleet and use it.
    """
    path = profile_file(profile)
    if path.exists():
        return load_json(path, {})
    if bundled_profile_files(profile):
        print(f"profile not found: {profile} ({path})")
        return install_bundled_profile(profile)
    die(f"profile not found: {profile} ({path})")


def wget_text(url: str) -> str:
    require_tool("wget")
    try:
        return subprocess.check_output(["wget", "-qO-", url], text=True, timeout=60)
    except Exception as e:
        raise RuntimeError(f"could not fetch {url}: {e}") from e


def sha256_iso_names(text: str, pattern: re.Pattern[str]) -> list[str]:
    names: list[str] = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        name = Path(parts[-1].lstrip("*")).name
        if pattern.match(name):
            names.append(name)
    return names


def iso_version_key(name: str) -> tuple[int, int, int]:
    m = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", name)
    if not m:
        return (0, 0, 0)
    return (int(m.group(1)), int(m.group(2)), int(m.group(3) or 0))


def debian_13_netinst_url() -> str:
    """Resolve the current Debian 13 amd64 netinst ISO from cdimage.debian.org."""
    sums_url = DEBIAN_CD_BASE + "SHA256SUMS"
    try:
        text = wget_text(sums_url)
    except RuntimeError as e:
        die(str(e))
    names = sha256_iso_names(text, DEBIAN_13_NETINST_RE)
    if not names:
        die(f"no debian-13 amd64 netinst ISO listed at {sums_url}")
    names.sort()
    return DEBIAN_CD_BASE + names[-1]


def ubuntu_family_iso_url(name: str) -> str | None:
    m = UBUNTU_FAMILY_ISO_RE.match(name)
    if not m:
        return None
    flavor = m.group("flavor")
    ver = m.group("ver")
    if flavor == "xubuntu":
        return f"https://cdimage.ubuntu.com/xubuntu/releases/{ver}/release/{name}"
    return f"https://releases.ubuntu.com/{ver}/{name}"


def current_ubuntu_family_iso(flavor: str, kind: str) -> tuple[str, str]:
    """Return (url, remote_filename) for the newest matching Ubuntu-family ISO."""
    pattern = re.compile(
        rf"^{re.escape(flavor)}-\d+\.\d+(?:\.\d+)?-{re.escape(kind)}-amd64\.iso$"
    )
    if flavor == "xubuntu":
        bases = [
            f"https://cdimage.ubuntu.com/xubuntu/releases/{ver}/release/"
            for ver in UBUNTU_RELEASE_CANDIDATES
        ]
    else:
        bases = [f"https://releases.ubuntu.com/{ver}/" for ver in UBUNTU_RELEASE_CANDIDATES]
    errors: list[str] = []
    for base in bases:
        sums_url = base + "SHA256SUMS"
        try:
            text = wget_text(sums_url)
        except RuntimeError as e:
            errors.append(str(e))
            continue
        names = sha256_iso_names(text, pattern)
        if names:
            names.sort(key=iso_version_key)
            filename = names[-1]
            return base + filename, filename
    detail = "; ".join(errors) if errors else "no matching ISO in SHA256SUMS"
    die(f"could not resolve current {flavor} {kind} amd64 ISO: {detail}")


def downloadable_iso(name: str) -> tuple[str, str] | None:
    """Return (url, label) for an ISO vmfleet knows how to wget, else None."""
    if name == DEBIAN_13_ISO_NAME:
        return debian_13_netinst_url(), "current Debian 13 amd64 netinst"
    aliases = {
        "xubuntu.iso": ("xubuntu", "desktop"),
        "xubuntu-desktop.iso": ("xubuntu", "desktop"),
        "xubuntu-minimal.iso": ("xubuntu", "minimal"),
        "ubuntu.iso": ("ubuntu", "desktop"),
        "ubuntu-desktop.iso": ("ubuntu", "desktop"),
        "ubuntu-server.iso": ("ubuntu", "live-server"),
    }
    if name in aliases:
        flavor, kind = aliases[name]
        url, remote = current_ubuntu_family_iso(flavor, kind)
        return url, f"current {flavor} {kind} ({remote})"
    url = ubuntu_family_iso_url(name)
    if url:
        return url, name
    return None


def resolve_iso_path(path: str | Path) -> Path:
    """Resolve an ISO path, mapping /isos and ./isos to ~/isos."""
    raw = Path(path).expanduser()
    parts = raw.parts
    if parts[:2] == ("/", "isos"):
        mapped = DEFAULT_ISO_DIR.joinpath(*parts[2:])
        print(f"note: using {mapped} instead of {raw}")
        return mapped
    if parts[:1] == ("isos",):
        return DEFAULT_ISO_DIR.joinpath(*parts[1:])
    if parts[:2] == (".", "isos"):
        return DEFAULT_ISO_DIR.joinpath(*parts[2:])
    if not raw.is_absolute():
        return Path.cwd() / raw
    return raw


def ensure_iso(path: str | Path, *, dry_run: bool = False) -> str:
    """Return an existing ISO path, or wget a known Debian/Ubuntu/Xubuntu image."""
    p = resolve_iso_path(path)
    if p.exists():
        if not p.is_file():
            die(f"ISO image is not a regular file: {p}")
        return str(p.resolve())
    spec = downloadable_iso(p.name)
    if spec is None:
        die(f"ISO image does not exist: {p}")
    url, label = spec
    print(f"ISO not found: {p}")
    print(f"downloading {label} to {p}")
    print(f"  {url}")
    if dry_run:
        print(f"$ mkdir -p {shell_quote(str(p.parent))}")
        print(f"$ wget --continue -O {shell_quote(str(p) + '.part')} {shell_quote(url)}")
        print(f"$ mv {shell_quote(str(p) + '.part')} {shell_quote(str(p))}")
        return str(p)
    require_tool("wget")
    p.parent.mkdir(parents=True, exist_ok=True)
    partial = Path(str(p) + ".part")
    run(["wget", "--continue", "-O", str(partial), url], sudo=False, dry_run=False)
    if not partial.is_file() or partial.stat().st_size == 0:
        die(f"downloaded ISO is missing or empty: {partial}")
    partial.replace(p)
    return str(p.resolve())


def read_file_bytes(path: str | Path, *, sudo: bool = False) -> bytes:
    p = str(Path(path).expanduser())
    try:
        return Path(p).read_bytes()
    except PermissionError:
        if not sudo:
            raise
        return subprocess.check_output(sudo_prefix(True) + ["cat", p])


def store_template_xml(
    *,
    profile: str,
    base_id: str,
    template_xml: str | Path,
    sudo: bool = False,
) -> str:
    """Copy a libvirt XML template into vmfleet's config store.

    Storing a snapshot avoids the classic bug where a profile points at a
    relative template path or a file that later gets moved/deleted.
    """
    src = Path(template_xml).expanduser()
    if not src.exists():
        die(
            f"template XML does not exist: {src}\n"
            "Pass an absolute path, or export a template first, e.g.:\n"
            "  sudo virsh dumpxml EXISTING_DOMAIN > ./template.xml"
        )
    data = read_file_bytes(src, sudo=sudo)

    # Parse once now so failures happen before a qcow2 clone is created.
    try:
        ET.fromstring(data)
    except ET.ParseError as e:
        die(f"template XML is not valid XML: {src}: {e}")

    dest = TEMPLATES_DIR / profile / f"{base_id}.xml"
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".tmp")
    tmp.write_bytes(data)
    tmp.replace(dest)
    return str(dest.resolve())


def sudo_prefix(use_sudo: bool) -> list[str]:
    if use_sudo and os.geteuid() != 0:
        return ["sudo"]
    return []


class CommandFailed(RuntimeError):
    pass


def run(cmd: list[str], *, sudo: bool = False, dry_run: bool = False) -> None:
    full = sudo_prefix(sudo) + cmd
    print("$ " + " ".join(shell_quote(x) for x in full))
    if not dry_run:
        try:
            subprocess.run(full, check=True)
        except subprocess.CalledProcessError as e:
            raise CommandFailed(
                f"command failed ({e.returncode}): "
                + " ".join(shell_quote(x) for x in full)
            ) from e


def capture(cmd: list[str], *, sudo: bool = False) -> str:
    full = sudo_prefix(sudo) + cmd
    return subprocess.check_output(full, text=True).strip()

def can_write_dir(path: str | Path) -> bool:
    """Return True when the current user can create files in this directory."""
    try:
        p = Path(path)
        while not p.exists() and p != p.parent:
            p = p.parent
        return bool(p.exists() and os.access(p, os.W_OK | os.X_OK))
    except Exception:
        return False


def effective_sudo(requested: bool, *paths: str | Path) -> bool:
    """Use sudo when asked, or when a target image/xml directory is not writable."""
    if requested:
        return True
    for path in paths:
        if path and not can_write_dir(path):
            print(f"note: using sudo; not writable: {path}")
            return True
    return False


def ensure_dir_for_output(path: Path, *, sudo: bool, dry_run: bool) -> None:
    """Create an output directory, using sudo only when needed/requested."""
    if path.exists():
        return
    if sudo:
        run(["install", "-d", str(path)], sudo=True, dry_run=dry_run)
    else:
        path.mkdir(parents=True, exist_ok=True)


def install_file(src: Path, dest: Path, *, sudo: bool, dry_run: bool, mode: str = "0644") -> None:
    """Install/copy a generated file to its final destination."""
    ensure_dir_for_output(dest.parent, sudo=sudo, dry_run=dry_run)
    if sudo and not can_write_dir(dest.parent):
        run(["install", "-m", mode, str(src), str(dest)], sudo=True, dry_run=dry_run)
    else:
        print(f"$ install -m {mode} {shell_quote(str(src))} {shell_quote(str(dest))}")
        if not dry_run:
            shutil.copy2(src, dest)
            dest.chmod(int(mode, 8))


def path_size(path: Path, *, sudo: bool) -> int | None:
    try:
        if path.exists():
            return path.stat().st_size
    except OSError:
        pass
    if sudo:
        try:
            return int(capture(["stat", "-c", "%s", str(path)], sudo=True))
        except Exception:
            return None
    return None


def stage_iso_for_qemu(iso_path: str, image_dir: Path, *, sudo: bool, dry_run: bool) -> str:
    """Copy an ISO into a libvirt-readable dir so qemu is not blocked by /home perms."""
    src = Path(iso_path).expanduser()
    try:
        src = src.resolve()
    except OSError:
        pass
    if str(src).startswith("/var/lib/libvirt/"):
        return str(src)
    dest_dir = image_dir if str(image_dir).startswith("/var/lib/libvirt/") else Path("/var/lib/libvirt/images")
    dest = dest_dir / src.name
    try:
        if dest.resolve() == src:
            return str(src)
    except OSError:
        pass
    src_size = path_size(src, sudo=False)
    dest_size = path_size(dest, sudo=sudo)
    if src_size is not None and dest_size == src_size:
        print(f"note: using libvirt-readable ISO {dest}")
        return str(dest)
    print(f"note: copying ISO to {dest} so qemu can read it")
    install_file(src, dest, sudo=sudo, dry_run=dry_run, mode="0644")
    return str(dest)


def remove_file(path: Path, *, sudo: bool, dry_run: bool) -> None:
    """Remove a file, using sudo when needed/requested."""
    if sudo and not can_write_dir(path.parent):
        run(["rm", "-f", str(path)], sudo=True, dry_run=dry_run)
    else:
        print(f"$ rm -f {shell_quote(str(path))}")
        if not dry_run:
            try:
                path.unlink()
            except FileNotFoundError:
                pass


def shell_quote(s: str) -> str:
    if not s:
        return "''"
    safe = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_+-=/:.,@%")
    if all(c in safe for c in s):
        return s
    return "'" + s.replace("'", "'\"'\"'") + "'"


def require_tool(name: str) -> None:
    if shutil.which(name) is None:
        die(f"required tool not found in PATH: {name}")


def current_base(profile_data: dict[str, Any], base_id: str | None) -> tuple[str, dict[str, Any]]:
    bid = base_id or profile_data.get("current_base")
    if not bid:
        die("profile has no current_base; use add-base --make-current or pass --base")
    bases = profile_data.get("bases", {})
    if bid not in bases:
        die(f"base id {bid!r} not found in profile")
    return bid, bases[bid]


def next_index(state: dict[str, Any], profile: str) -> int:
    pst = state.setdefault("profiles", {}).setdefault(profile, {})
    n = int(pst.get("next_index", 1))
    pst["next_index"] = n + 1
    return n


def mode_bits(path: str | Path) -> int:
    return Path(path).stat().st_mode & 0o777


def mode_string(path: str | Path) -> str:
    return f"{mode_bits(path):04o}"


def has_write_bits(path: str | Path) -> bool:
    return bool(mode_bits(path) & 0o222)


def is_readonly_file(path: str | Path) -> bool:
    return not has_write_bits(path)


def protect_base_image(
    image: str | Path,
    *,
    sudo: bool = False,
    dry_run: bool = False,
    immutable: bool = False,
) -> None:
    """Remove all write bits from a base image, and optionally set chattr +i."""
    image_path = str(image)
    if not Path(image_path).exists():
        die(f"base image does not exist: {image_path}")

    run(["chmod", "a-w", image_path], sudo=sudo, dry_run=dry_run)

    if immutable:
        require_tool("chattr")
        run(["chattr", "+i", image_path], sudo=sudo, dry_run=dry_run)


def unprotect_base_image(
    image: str | Path,
    *,
    sudo: bool = False,
    dry_run: bool = False,
    immutable: bool = False,
) -> None:
    """Undo protection for emergency maintenance. Prefer promoting a new base instead."""
    image_path = str(image)
    if not Path(image_path).exists():
        die(f"base image does not exist: {image_path}")

    if immutable:
        require_tool("chattr")
        run(["chattr", "-i", image_path], sudo=sudo, dry_run=dry_run)

    run(["chmod", "u+w", image_path], sudo=sudo, dry_run=dry_run)


def mark_base_protected(
    base: dict[str, Any],
    *,
    read_only: bool,
    immutable: bool = False,
) -> None:
    base["read_only"] = bool(read_only)
    base["immutable"] = bool(immutable)
    if read_only:
        base["locked_at"] = now_iso()
    else:
        base["unlocked_at"] = now_iso()


def base_readonly_policy(profile_data: dict[str, Any]) -> bool:
    """Whether vmfleet should enforce filesystem-level read-only bases.

    Older vmfleet versions used base_readonly=True to chmod bases to 0444 and
    then refused to clone if the file was writable.  In practice libvirt/QEMU
    may need to open or lock backing files in ways that do not play nicely with
    chmod a-w, so current versions do NOT enforce this by default and ignore the
    legacy base_readonly flag for clone safety checks.

    Set enforce_filesystem_readonly=True only if you intentionally use
    lock-base and know it works on your libvirt/qemu setup.
    """
    return bool(profile_data.get("enforce_filesystem_readonly", False))


def verify_base_is_readonly(profile: str, base_id: str, base: dict[str, Any]) -> None:
    image = base.get("image")
    if not image:
        die(f"base {base_id!r} has no image path")
    if not Path(image).exists():
        die(f"base image does not exist: {image}")
    if has_write_bits(image):
        try:
            mode = mode_string(image)
        except OSError:
            mode = "unknown"
        die(
            "base image is writable, refusing to clone from it:\n"
            f"  profile: {profile}\n"
            f"  base:    {base_id}\n"
            f"  image:   {image}\n"
            f"  mode:    {mode}\n\n"
            "Fix it with:\n"
            f"  vmfleet.py lock-base {profile} --base {base_id} --sudo\n\n"
            "Or explicitly disable read-only enforcement in the profile if you really want writable bases."
        )


def xml_find_or_make(parent: ET.Element, tag: str) -> ET.Element:
    child = parent.find(tag)
    if child is None:
        child = ET.SubElement(parent, tag)
    return child


def remove_child(parent: ET.Element, tag: str) -> None:
    child = parent.find(tag)
    if child is not None:
        parent.remove(child)


def ensure_serial_console_devices(root: ET.Element) -> list[str]:
    """Ensure libvirt XML has a ttyS0 serial device and matching console."""
    devices = root.find("devices")
    if devices is None:
        die("domain XML has no <devices> section")

    changes: list[str] = []

    serial_found = False
    for serial in devices.findall("serial"):
        target = serial.find("target")
        if target is not None and target.get("port", "0") == "0":
            serial_found = True
            if serial.get("type") != "pty":
                serial.set("type", "pty")
                changes.append("set serial port 0 type=pty")
            if target.get("type") != "isa-serial":
                target.set("type", "isa-serial")
                changes.append("set serial port 0 target=isa-serial")
            model = target.find("model")
            if model is None:
                model = ET.SubElement(target, "model")
                model.set("name", "isa-serial")
                changes.append("add isa-serial model to serial port 0")
            elif model.get("name") != "isa-serial":
                model.set("name", "isa-serial")
                changes.append("set serial port 0 model=isa-serial")
            break

    if not serial_found:
        serial = ET.SubElement(devices, "serial", {"type": "pty"})
        target = ET.SubElement(serial, "target", {"type": "isa-serial", "port": "0"})
        ET.SubElement(target, "model", {"name": "isa-serial"})
        changes.append("add libvirt serial port ttyS0")

    console_found = False
    for console in devices.findall("console"):
        target = console.find("target")
        if (
            target is not None
            and target.get("type") == "serial"
            and target.get("port", "0") == "0"
        ):
            console_found = True
            if console.get("type") != "pty":
                console.set("type", "pty")
                changes.append("set serial console type=pty")
            break

    if not console_found:
        console = ET.SubElement(devices, "console", {"type": "pty"})
        ET.SubElement(console, "target", {"type": "serial", "port": "0"})
        changes.append("add libvirt console for ttyS0")

    return changes


def serial_console_xml_bytes(xml_bytes: bytes) -> tuple[bytes, list[str]]:
    """Return XML bytes with ttyS0 serial/console devices ensured."""
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as e:
        die(f"could not parse domain XML while enabling serial console: {e}")
    changes = ensure_serial_console_devices(root)
    tree = ET.ElementTree(root)
    ET.indent(tree, space="  ")
    return ET.tostring(root, encoding="utf-8", xml_declaration=True), changes


def update_existing_domain_serial_console(
    *,
    domain_name: str,
    recorded_xml: str | Path | None,
    sudo: bool,
    dry_run: bool,
) -> list[str]:
    """Enable serial/console devices for an existing stopped domain or staged XML."""
    defined, dom_state = virsh_domain_info(domain_name, sudo=sudo)
    if defined and dom_state.lower() == "running":
        die(f"domain must be shut off before enabling serial console: {domain_name}")

    if defined:
        xml_bytes = capture(["virsh", "dumpxml", domain_name], sudo=sudo).encode("utf-8")
        patched, changes = serial_console_xml_bytes(xml_bytes)
        if changes:
            tmp = write_temp_upload_file(patched, prefix="vmfleet-serial-xml-")
            try:
                run(["virsh", "define", str(tmp)], sudo=sudo, dry_run=dry_run)
            finally:
                try:
                    tmp.unlink()
                except FileNotFoundError:
                    pass
        else:
            changes = ["libvirt serial console already configured"]

        # Keep a separately recorded/staged XML file in sync when it exists.
        if recorded_xml:
            recorded = Path(recorded_xml)
            try:
                exists = recorded.exists()
            except PermissionError:
                exists = False
            if exists:
                tmp = write_temp_upload_file(patched, prefix="vmfleet-serial-recorded-")
                try:
                    install_file(tmp, recorded, sudo=sudo, dry_run=dry_run)
                finally:
                    try:
                        tmp.unlink()
                    except FileNotFoundError:
                        pass
        return changes

    if not recorded_xml:
        die(
            f"--enable-serial-console needs a defined domain or recorded XML for {domain_name}"
        )

    recorded = Path(recorded_xml)
    try:
        xml_bytes = read_file_bytes(recorded, sudo=sudo)
    except FileNotFoundError:
        die(f"recorded clone XML does not exist: {recorded}")
    patched, changes = serial_console_xml_bytes(xml_bytes)
    if changes:
        tmp = write_temp_upload_file(patched, prefix="vmfleet-serial-recorded-")
        try:
            install_file(tmp, recorded, sudo=sudo, dry_run=dry_run)
        finally:
            try:
                tmp.unlink()
            except FileNotFoundError:
                pass
    else:
        changes = ["libvirt serial console already configured"]
    return changes


def render_libvirt_xml(
    *,
    template_xml: str,
    out_xml: str,
    vm_name: str,
    disk_image: str,
    memory_mib: int,
    vcpus: int,
    network: str | None,
    mac_address: str | None = None,
    enable_serial_console: bool = False,
) -> None:
    tree = ET.parse(template_xml)
    root = tree.getroot()

    xml_find_or_make(root, "name").text = vm_name

    # Avoid duplicate UUIDs and stale UEFI NVRAM paths from the template.
    remove_child(root, "uuid")
    os_node = root.find("os")
    if os_node is not None:
        remove_child(os_node, "nvram")

    for tag in ("memory", "currentMemory"):
        node = xml_find_or_make(root, tag)
        node.set("unit", "MiB")
        node.text = str(memory_mib)

    vcpu_node = xml_find_or_make(root, "vcpu")
    vcpu_node.text = str(vcpus)

    devices = root.find("devices")
    if devices is None:
        die("template XML has no <devices> section")

    disk_done = False
    for disk in devices.findall("disk"):
        if disk.get("device") != "disk":
            continue
        driver = disk.find("driver")
        if driver is None:
            driver = ET.SubElement(disk, "driver")
        driver.set("name", "qemu")
        driver.set("type", "qcow2")

        source = disk.find("source")
        if source is None:
            source = ET.SubElement(disk, "source")
        source.attrib.clear()
        source.set("file", disk_image)
        disk_done = True
        break

    if not disk_done:
        die("template XML has no <disk device='disk'> entry")

    for interface in devices.findall("interface"):
        # Remove the template MAC so clones do not duplicate the base VM identity.
        remove_child(interface, "mac")
        if mac_address:
            interface.insert(0, ET.Element("mac", {"address": mac_address}))
        if network:
            source = interface.find("source")
            if source is None:
                source = ET.SubElement(interface, "source")
            source.attrib.clear()
            source.set("network", network)
        break

    if enable_serial_console:
        ensure_serial_console_devices(root)

    ET.indent(tree, space="  ")
    Path(out_xml).parent.mkdir(parents=True, exist_ok=True)
    tree.write(out_xml, encoding="utf-8", xml_declaration=True)


def generate_libvirt_mac() -> str:
    """Generate a locally unique-looking libvirt/QEMU MAC address."""
    return "52:54:00:%02x:%02x:%02x" % tuple(secrets.token_bytes(3))


def first_mac_from_xml_text(xml_text: str) -> str | None:
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return None
    for interface in root.findall("./devices/interface"):
        mac = interface.find("mac")
        if mac is not None and mac.get("address"):
            return str(mac.get("address"))
    return None


def first_mac_from_xml_file(xml_path: str | Path) -> str | None:
    try:
        return first_mac_from_xml_text(Path(xml_path).read_text(encoding="utf-8"))
    except Exception:
        return None


def validate_guest_path(path: str) -> str:
    if not path.startswith("/"):
        die(f"guest path must be absolute: {path}")
    if "\x00" in path or "\n" in path:
        die(f"guest path contains invalid characters: {path!r}")
    return path


def validate_linux_username(user: str) -> str:
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]{0,31}", user):
        die(f"unsafe or unsupported username for sudoers file: {user!r}")
    return user


def validate_hostname(hostname: str) -> str:
    """Validate a Linux hostname/FQDN and normalize it to lowercase."""
    hostname = hostname.strip().lower().rstrip(".")
    if not hostname:
        die("hostname may not be empty")
    if len(hostname) > 253:
        die(f"hostname is too long: {hostname!r}")
    labels = hostname.split(".")
    label_re = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
    for label in labels:
        if not label_re.fullmatch(label):
            die(
                f"unsafe or unsupported hostname: {hostname!r}\n"
                "Use letters, numbers, hyphens, and optional dots; labels must not start/end with hyphen."
            )
    return hostname


def parse_guest_write_file(spec: str) -> tuple[str, str]:
    if "=" not in spec:
        die("--write-file must be GUEST_PATH=HOST_FILE")
    guest_path, host_path = spec.split("=", 1)
    guest_path = validate_guest_path(guest_path)
    host_path = abspath(host_path)
    if not Path(host_path).exists():
        die(f"host file for --write-file does not exist: {host_path}")
    if not Path(host_path).is_file():
        die(f"host file for --write-file is not a regular file: {host_path}")
    return guest_path, host_path


def parse_guest_write_text(spec: str) -> tuple[str, str]:
    if "=" not in spec:
        die("--write-text must be GUEST_PATH=TEXT")
    guest_path, content = spec.split("=", 1)
    return validate_guest_path(guest_path), content



def recipe_list(value: str) -> list[str]:
    """Parse a comma/newline/whitespace-separated INI list."""
    return [item for item in re.split(r"[\s,]+", value.strip()) if item]


def recipe_expand(value: str, *, user: str | None, home: str | None, field: str) -> str:
    """Expand the deliberately small {user}/{home} placeholder set."""
    if ("{user}" in value or "{home}" in value) and not user:
        die(f"{field} uses {{user}} or {{home}}, but no guest user is set")
    try:
        return value.format(user=user or "", home=home or "")
    except KeyError as e:
        die(f"{field} uses unsupported placeholder {e!s}; only {{user}} and {{home}} are supported")
    except ValueError as e:
        die(f"{field} has invalid placeholder syntax: {e}")


def parse_recipe_file_section(
    parser: configparser.ConfigParser,
    section: str,
    *,
    user: str | None,
    home: str | None,
) -> list[dict[str, str]]:
    """Parse guest-path = host-file sections."""
    items: list[dict[str, str]] = []
    if not parser.has_section(section):
        return items
    for guest_path_raw, host_path_raw in parser.items(section):
        guest_path = recipe_expand(
            guest_path_raw.strip(),
            user=user,
            home=home,
            field=f"[{section}] {guest_path_raw}",
        )
        guest_path = validate_guest_path(guest_path)
        host_path_expanded = recipe_expand(
            host_path_raw.strip(),
            user=user,
            home=home,
            field=f"[{section}] {guest_path_raw} host path",
        )
        host_path = Path(host_path_expanded).expanduser().resolve()
        if not host_path.exists():
            die(f"{section} source for {guest_path} does not exist: {host_path}")
        if not host_path.is_file():
            die(f"{section} source for {guest_path} is not a regular file: {host_path}")
        items.append({"guest_path": guest_path, "host_path": str(host_path)})
    return items


def parse_recipe_dir_section(
    parser: configparser.ConfigParser,
    section: str,
    *,
    user: str | None,
    home: str | None,
) -> list[dict[str, str]]:
    """Parse guest-dir = host-dir sections."""
    items: list[dict[str, str]] = []
    if not parser.has_section(section):
        return items
    for guest_dir_raw, host_dir_raw in parser.items(section):
        guest_dir = recipe_expand(
            guest_dir_raw.strip(),
            user=user,
            home=home,
            field=f"[{section}] {guest_dir_raw}",
        )
        guest_dir = validate_guest_path(guest_dir)
        host_dir_expanded = recipe_expand(
            host_dir_raw.strip(),
            user=user,
            home=home,
            field=f"[{section}] {guest_dir_raw} host directory",
        )
        host_dir = Path(host_dir_expanded).expanduser().resolve()
        if not host_dir.exists():
            die(f"{section} source for {guest_dir} does not exist: {host_dir}")
        if not host_dir.is_dir():
            die(f"{section} source for {guest_dir} is not a directory: {host_dir}")
        items.append({"guest_dir": guest_dir, "host_dir": str(host_dir)})
    return items


def load_provisioning_recipe(path: str | Path, *, guest_user_override: str | None = None) -> dict[str, Any]:
    """Load a clone provisioning recipe from an INI file.

    Supported sections:
      [guest]    user, home
      [packages] items = tmux, vim, zsh
      [configs]        /guest/path = /host/path
      [extra-configs]  /guest/path = /host/path copied with --install-extras
      [extra-dirs]     /guest/dir = /host/dir copied recursively with --install-extras
      [extras]         descriptive-name = shell command run inside the offline guest
    """
    recipe_path = Path(path).expanduser()
    if not recipe_path.exists():
        die(f"provisioning recipe does not exist: {recipe_path}")
    if not recipe_path.is_file():
        die(f"provisioning recipe is not a regular file: {recipe_path}")

    parser = configparser.ConfigParser(interpolation=None, empty_lines_in_values=True)
    parser.optionxform = str  # Guest file paths are case-sensitive.
    try:
        with recipe_path.open("r", encoding="utf-8") as f:
            parser.read_file(f)
    except (OSError, configparser.Error) as e:
        die(f"could not read provisioning recipe {recipe_path}: {e}")

    recipe_user = ""
    if parser.has_section("guest"):
        recipe_user = parser.get("guest", "user", fallback="").strip()
    user = (guest_user_override or recipe_user or "").strip() or None
    if user:
        user = validate_linux_username(user)

    home_template = "/home/{user}"
    if parser.has_section("guest"):
        home_template = parser.get("guest", "home", fallback=home_template).strip() or home_template
    home = recipe_expand(home_template, user=user, home=None, field="[guest] home") if user else None
    if home:
        home = validate_guest_path(home)

    packages: list[str] = []
    if parser.has_section("packages"):
        package_value = parser.get("packages", "items", fallback="")
        packages = recipe_list(package_value)
        for package in packages:
            if any(ch in package for ch in "\x00\n\r"):
                die(f"invalid package name in provisioning recipe: {package!r}")

    configs = parse_recipe_file_section(parser, "configs", user=user, home=home)
    extra_configs = parse_recipe_file_section(parser, "extra-configs", user=user, home=home)
    extra_dirs = parse_recipe_dir_section(parser, "extra-dirs", user=user, home=home)

    extras: list[dict[str, str]] = []
    if parser.has_section("extras"):
        for name, command_raw in parser.items("extras"):
            command = recipe_expand(
                command_raw.strip(),
                user=user,
                home=home,
                field=f"[extras] {name}",
            )
            if not command:
                die(f"[extras] {name} has an empty command")
            extras.append({"name": name, "command": command})

    plugins: list[dict[str, str]] = []
    if parser.has_section("plugins"):
        if not user or not home:
            die("[plugins] requires [guest] user = NAME (or --guest-user NAME)")
        for plugin_name_raw, host_dir_raw in parser.items("plugins"):
            plugin_name = plugin_name_raw.strip()
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", plugin_name):
                die(
                    f"unsafe plugin name in [plugins]: {plugin_name!r}; "
                    "use letters, numbers, dot, underscore, or dash only"
                )
            host_dir_text = recipe_expand(
                host_dir_raw.strip(),
                user=user,
                home=home,
                field=f"[plugins] {plugin_name}",
            )
            host_dir = Path(host_dir_text).expanduser().resolve()
            if not host_dir.exists():
                die(f"plugin source for {plugin_name} does not exist: {host_dir}")
            if not host_dir.is_dir():
                die(f"plugin source for {plugin_name} is not a directory: {host_dir}")
            plugins.append({
                "name": plugin_name,
                "host_dir": str(host_dir),
                "guest_dir": f"{home}/.oh-my-zsh/custom/plugins/{plugin_name}",
            })

    return {
        "path": str(recipe_path.resolve()),
        "guest_user": user,
        "guest_home": home or "",
        "packages": packages,
        "configs": configs,
        "extra_configs": extra_configs,
        "extra_dirs": extra_dirs,
        "extras": extras,
        "plugins": plugins,
    }


def resolve_provisioning_request(args: argparse.Namespace) -> dict[str, Any] | None:
    """Resolve clone/guest-customize provisioning flags into one concrete plan."""
    requested = bool(
        getattr(args, "install_packages", False)
        or getattr(args, "install_configs", False)
        or getattr(args, "install_extras", False)
        or getattr(args, "make_default_shell_zsh", False)
        or getattr(args, "openclaw_extras", False)
    )
    if not requested:
        return None

    recipe_arg = getattr(args, "provision", None)
    if not recipe_arg:
        die(
            "provisioning was requested, but no recipe was supplied.\n"
            "Add --provision /path/to/vmfleet-provision.ini"
        )

    plan = load_provisioning_recipe(
        recipe_arg,
        guest_user_override=getattr(args, "guest_user", None),
    )
    selected_packages = plan["packages"] if getattr(args, "install_packages", False) else []
    selected_configs = plan["configs"] if getattr(args, "install_configs", False) else []
    selected_extra_configs = plan["extra_configs"] if getattr(args, "install_extras", False) else []
    selected_extra_dirs = plan["extra_dirs"] if getattr(args, "install_extras", False) else []
    selected_extras = plan["extras"] if getattr(args, "install_extras", False) else []
    selected_plugins = plan["plugins"] if getattr(args, "install_extras", False) else []

    if getattr(args, "install_packages", False) and not selected_packages:
        die(f"--install-packages was requested, but [packages] items is empty in {plan['path']}")
    if getattr(args, "install_configs", False) and not selected_configs:
        die(f"--install-configs was requested, but [configs] is empty in {plan['path']}")
    if getattr(args, "install_extras", False) and not (selected_extras or selected_plugins or selected_extra_configs or selected_extra_dirs):
        die(f"--install-extras was requested, but [extras], [plugins], [extra-configs], and [extra-dirs] are all empty in {plan['path']}")
    if getattr(args, "openclaw_extras", False) and not getattr(args, "install_extras", False):
        die("--openclaw-extras is an extension of --install-extras; pass both flags")
    if getattr(args, "openclaw_extras", False) and not plan["guest_user"]:
        die(
            "--openclaw-extras needs a guest user.\n"
            "Set [guest] user = NAME in the provisioning recipe, or pass --guest-user NAME."
        )
    if getattr(args, "make_default_shell_zsh", False) and not plan["guest_user"]:
        die(
            "--make-default-shell-zsh needs a guest user.\n"
            "Set [guest] user = NAME in the provisioning recipe, or pass --guest-user NAME."
        )

    return {
        "path": plan["path"],
        "guest_user": plan["guest_user"],
        "guest_home": plan["guest_home"],
        "packages": selected_packages,
        "configs": selected_configs,
        "extra_configs": selected_extra_configs,
        "extra_dirs": selected_extra_dirs,
        "extras": selected_extras,
        "plugins": selected_plugins,
        "openclaw_extras": bool(getattr(args, "openclaw_extras", False)),
        "openclaw_github_token_file": getattr(args, "openclaw_github_token_file", None),
        "make_default_shell_zsh": bool(getattr(args, "make_default_shell_zsh", False)),
    }

def build_netplan_for_mac(mac: str, *, iface: str, dhcp6: bool = False, optional: bool = True) -> str:
    # Keep this intentionally close to subiquity's common output, but update
    # the MAC to the clone's actual libvirt MAC.  This avoids the cloned guest
    # ignoring the new virtual NIC because the installed netplan file still
    # matches the base VM's MAC.
    #
    # Clone-friendly defaults:
    #   * dhcp-identifier: mac prevents cloned /etc/machine-id/DUID collisions.
    #   * dhcp6 defaults false because IPv6/DHCPv6 often causes network-online
    #     boot waits on small libvirt NAT networks.
    #   * optional: true prevents systemd-networkd-wait-online from blocking
    #     boot forever if the link/DHCP is slow or unavailable.
    dhcp6_text = "true" if dhcp6 else "false"
    optional_text = "true" if optional else "false"
    return (
        "# This file was updated by vmfleet for this clone's libvirt MAC\n"
        "network:\n"
        "  ethernets:\n"
        f"    {iface}:\n"
        "      dhcp4: true\n"
        "      dhcp-identifier: mac\n"
        f"      dhcp6: {dhcp6_text}\n"
        f"      optional: {optional_text}\n"
        "      match:\n"
        f"        macaddress: '{mac}'\n"
        f"      set-name: {iface}\n"
        "  version: 2\n"
    )


def write_temp_upload_file(content: bytes, *, prefix: str) -> Path:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=prefix, dir=str(STATE_DIR))
    with os.fdopen(fd, "wb") as f:
        f.write(content)
    p = Path(name)
    p.chmod(0o644)
    return p



OPENCLAW_COMPLETION_SNIPPET_TEMPLATE = """# OpenClaw Completion
[ -f "{home}/.openclaw/completions/openclaw.zsh" ] && source "{home}/.openclaw/completions/openclaw.zsh"
"""

OPENCLAW_NVM_SNIPPET = """# NVM (vmfleet --openclaw-extras)
export NVM_DIR="$HOME/.nvm"
[ -s "$NVM_DIR/nvm.sh" ] && . "$NVM_DIR/nvm.sh"
[ -s "$NVM_DIR/bash_completion" ] && . "$NVM_DIR/bash_completion"
"""


def operator_home() -> Path:
    """Home of the person who invoked vmfleet, even if the process is root via sudo."""
    sudo_user = os.environ.get("SUDO_USER")
    if sudo_user and os.geteuid() == 0:
        try:
            import pwd

            return Path(pwd.getpwnam(sudo_user).pw_dir)
        except KeyError:
            return Path("/home") / sudo_user
    return Path.home()


def operator_openclaw_config_dir() -> Path:
    return operator_home() / ".config/openclaw"


def resolve_openclaw_github_token_file(path: str | None) -> Path | None:
    """Return a host token file to copy, or None if the default path is absent."""
    candidates: list[Path] = []
    if path:
        candidates.append(Path(path).expanduser())
    else:
        candidates.append(operator_home() / ".config/openclaw/github_token")
        candidates.append(Path.home() / ".config/openclaw/github_token")
        sudo_user = os.environ.get("SUDO_USER")
        if sudo_user:
            candidates.append(Path("/home") / sudo_user / ".config/openclaw/github_token")
    seen: set[str] = set()
    tried: list[str] = []
    for raw in candidates:
        tried.append(str(raw))
        try:
            p = raw.expanduser().resolve()
        except OSError:
            continue
        key = str(p)
        if key in seen:
            continue
        seen.add(key)
        if p.is_file():
            return p
    if path:
        die(
            f"--openclaw-github-token-file does not exist: {path}\n"
            "looked at: " + ", ".join(tried)
        )
    return None


def github_cli_apt_install_command() -> str:
    """Install gh from cli.github.com, not a distro snapshot or snap."""
    return (
        "sh -c "
        + shell_quote(
            "set -e; "
            "install -d -m 0755 /etc/apt/keyrings; "
            "if command -v curl >/dev/null; then "
            "curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg -o /etc/apt/keyrings/githubcli-archive-keyring.gpg; "
            "elif command -v wget >/dev/null; then "
            "wget -qO /etc/apt/keyrings/githubcli-archive-keyring.gpg https://cli.github.com/packages/githubcli-archive-keyring.gpg; "
            "else "
            "apt-get update; DEBIAN_FRONTEND=noninteractive apt-get install -y curl; "
            "curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg -o /etc/apt/keyrings/githubcli-archive-keyring.gpg; "
            "fi; "
            "chmod 0644 /etc/apt/keyrings/githubcli-archive-keyring.gpg; "
            "arch=$(dpkg --print-architecture); "
            "printf '%s\\n' \"deb [arch=$arch signed-by=/etc/apt/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main\" "
            "> /etc/apt/sources.list.d/github-cli.list; "
            "apt-get update; "
            "DEBIAN_FRONTEND=noninteractive apt-get install -y gh; "
            "command -v gh >/dev/null"
        )
    )


def firefox_mozilla_apt_install_command() -> str:
    """Install real Firefox from packages.mozilla.org, not Ubuntu's snap stub."""
    return (
        "sh -c "
        + shell_quote(
            "set -e; "
            "install -d -m 0755 /etc/apt/keyrings; "
            "if command -v curl >/dev/null; then "
            "curl -fsSL https://packages.mozilla.org/apt/repo-signing-key.gpg -o /etc/apt/keyrings/packages.mozilla.org.asc; "
            "elif command -v wget >/dev/null; then "
            "wget -qO /etc/apt/keyrings/packages.mozilla.org.asc https://packages.mozilla.org/apt/repo-signing-key.gpg; "
            "else "
            "apt-get update; DEBIAN_FRONTEND=noninteractive apt-get install -y curl; "
            "curl -fsSL https://packages.mozilla.org/apt/repo-signing-key.gpg -o /etc/apt/keyrings/packages.mozilla.org.asc; "
            "fi; "
            "chmod 0644 /etc/apt/keyrings/packages.mozilla.org.asc; "
            "printf '%s\\n' 'deb [signed-by=/etc/apt/keyrings/packages.mozilla.org.asc] https://packages.mozilla.org/apt mozilla main' "
            "> /etc/apt/sources.list.d/mozilla.list; "
            "printf '%s\\n' 'Package: *' 'Pin: origin packages.mozilla.org' 'Pin-Priority: 1000' '' "
            "'Package: firefox*' 'Pin: release o=Ubuntu' 'Pin-Priority: -1' "
            "> /etc/apt/preferences.d/mozilla; "
            "apt-get update; "
            "DEBIAN_FRONTEND=noninteractive apt-get install -y firefox; "
            "test -x /usr/bin/firefox; "
            "if grep -q 'snap install firefox' /usr/bin/firefox; then "
            "echo 'error: firefox is still the Ubuntu snap stub' >&2; exit 1; fi"
        )
    )


def openclaw_nvm_install_command(guest_user: str) -> str:
    """Install nvm, Node 26, and openclaw as the guest user."""
    url = f"https://raw.githubusercontent.com/nvm-sh/nvm/{NVM_INSTALL_VERSION}/install.sh"
    inner = (
        "set -e; "
        "export NVM_DIR=\"$HOME/.nvm\"; "
        f"curl -fsSL {url} | bash; "
        ". \"$NVM_DIR/nvm.sh\"; "
        f"nvm install {NVM_NODE_VERSION}; "
        f"nvm alias default {NVM_NODE_VERSION}; "
        "npm install -g openclaw@latest --allow-scripts=openclaw; "
        "mkdir -p \"$HOME/.config/openclaw\"; "
        "test -s \"$NVM_DIR/nvm.sh\"; "
        "command -v node >/dev/null; "
        "command -v openclaw >/dev/null"
    )
    return f"su - {shell_quote(guest_user)} -s /bin/bash -c {shell_quote(inner)}"


def openclaw_nvm_shell_rc_command(guest_user: str) -> str:
    """Source nvm from zsh/bash rc files. nvm install.sh only patches the shell that ran it."""
    inner = (
        "set -e; "
        "marker='NVM (vmfleet --openclaw-extras)'; "
        "for rc in \"$HOME/.zshrc\" \"$HOME/.zprofile\" \"$HOME/.bashrc\"; do "
        "touch \"$rc\"; "
        "if ! grep -q \"$marker\" \"$rc\"; then "
        "printf '%s\\n' '' "
        "'# NVM (vmfleet --openclaw-extras)' "
        "'export NVM_DIR=\"$HOME/.nvm\"' "
        "'[ -s \"$NVM_DIR/nvm.sh\" ] && . \"$NVM_DIR/nvm.sh\"' "
        "'[ -s \"$NVM_DIR/bash_completion\" ] && . \"$NVM_DIR/bash_completion\"' "
        ">> \"$rc\"; "
        "fi; "
        "done"
    )
    return f"su - {shell_quote(guest_user)} -s /bin/bash -c {shell_quote(inner)}"


def maybe_patch_zshrc_for_openclaw(host_path: Path, *, guest_home: str, openclaw_extras: bool) -> tuple[Path, str | None]:
    """Return original or temporary .zshrc, optionally with OpenClaw completion and nvm appended."""
    if not openclaw_extras:
        return host_path, None

    content = host_path.read_text(encoding="utf-8")
    added: list[str] = []
    for marker, snippet in (
        ("# OpenClaw Completion", OPENCLAW_COMPLETION_SNIPPET_TEMPLATE.format(home=guest_home)),
        ("# NVM (vmfleet --openclaw-extras)", OPENCLAW_NVM_SNIPPET),
    ):
        if marker not in content:
            if content and not content.endswith("\n"):
                content += "\n"
            content += "\n" + snippet.rstrip() + "\n"
            added.append(marker)
    if added:
        action = "append " + ", ".join(added) + " to copied .zshrc"
    else:
        action = "OpenClaw nvm/completion snippets already present in copied .zshrc"

    tmp = write_temp_upload_file(content.encode("utf-8"), prefix="vmfleet-zshrc-")
    return tmp, action


def make_directory_contents_archive(source: Path, *, prefix: str) -> Path:
    """Create a tarball containing the *contents* of a directory."""
    if not source.is_dir():
        die(f"directory source is no longer a directory: {source}")
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    fd, archive_name = tempfile.mkstemp(
        prefix=prefix,
        suffix=".tar.gz",
        dir=str(STATE_DIR),
    )
    os.close(fd)
    archive = Path(archive_name)
    try:
        with tarfile.open(archive, "w:gz") as tf:
            for child in sorted(source.iterdir(), key=lambda p: p.name):
                tf.add(child, arcname=child.name, recursive=True)
        archive.chmod(0o644)
        return archive
    except Exception:
        try:
            archive.unlink()
        except FileNotFoundError:
            pass
        raise


def make_plugin_archive(plugin: dict[str, str]) -> Path:
    """Create a temporary archive containing one plugin directory at its guest name."""
    name = str(plugin["name"])
    source = Path(str(plugin["host_dir"]))
    if not source.is_dir():
        die(f"plugin source is no longer a directory: {source}")

    STATE_DIR.mkdir(parents=True, exist_ok=True)
    fd, archive_name = tempfile.mkstemp(
        prefix=f"vmfleet-plugin-{name}-",
        suffix=".tar.gz",
        dir=str(STATE_DIR),
    )
    os.close(fd)
    archive = Path(archive_name)
    try:
        with tarfile.open(archive, "w:gz") as tf:
            # arcname ensures the destination is <plugins>/<plugin-name>, not
            # the source's absolute host path.
            tf.add(source, arcname=name, recursive=True)
        archive.chmod(0o644)
        return archive
    except Exception:
        try:
            archive.unlink()
        except FileNotFoundError:
            pass
        raise

def guest_passwd_map(image: str | Path, *, sudo: bool) -> dict[str, int]:
    """Read username -> uid from the guest image /etc/passwd."""
    require_tool("virt-cat")
    full = sudo_prefix(sudo) + ["virt-cat", "-a", str(image), "/etc/passwd"]
    try:
        out = subprocess.check_output(full, text=True, stderr=subprocess.DEVNULL)
    except Exception as e:
        die(
            f"could not read guest /etc/passwd from {image}: {e}\n"
            "Install libguestfs-tools, or pass --guest-user NAME matching an account in the image."
        )
    users: dict[str, int] = {}
    for line in out.splitlines():
        parts = line.split(":")
        if len(parts) < 3:
            continue
        try:
            users[parts[0]] = int(parts[2])
        except ValueError:
            continue
    return users


def resolve_guest_user_for_image(
    image: str | Path,
    *,
    requested: str | None,
    sudoers: list[str],
    sudo: bool,
) -> str:
    """Pick a user that actually exists in the guest image."""
    users = guest_passwd_map(image, sudo=sudo)
    logins = {
        name: uid
        for name, uid in users.items()
        if uid >= 1000 and name not in {"nobody", "nfsnobody"}
    }
    if requested and requested in users:
        return requested
    if requested:
        print(f"note: guest user {requested!r} does not exist in this image")
    for name in sudoers:
        if name in users:
            print(f"note: using existing guest account {name!r} from --sudoers-nopasswd")
            return name
    if len(logins) == 1:
        name = next(iter(logins))
        print(f"note: using existing guest account {name!r} (only uid>=1000 user in image)")
        return name
    found = (
        ", ".join(f"{n} (uid {uid})" for n, uid in sorted(logins.items(), key=lambda kv: kv[1]))
        or "none"
    )
    die(
        f"guest user {requested!r} does not exist in this image.\n"
        f"login accounts: {found}\n"
        "Pass --guest-user NAME for the account inside the guest "
        "(Xubuntu/Ubuntu installer accounts are often candr or ubuntu, not debian)."
    )


def reload_provisioning_for_user(provisioning: dict[str, Any], user: str) -> dict[str, Any]:
    """Re-expand recipe paths/commands for a guest user that exists in the image."""
    path = provisioning.get("path")
    if not path:
        provisioning["guest_user"] = user
        provisioning["guest_home"] = f"/home/{user}"
        return provisioning
    fresh = load_provisioning_recipe(path, guest_user_override=user)

    def remap(selected: list[Any], fresh_items: list[Any], key: str) -> list[Any]:
        by_key = {str(item.get(key)): item for item in fresh_items if item.get(key) is not None}
        return [by_key.get(str(item.get(key)), item) for item in selected]

    provisioning["guest_user"] = fresh["guest_user"]
    provisioning["guest_home"] = fresh["guest_home"]
    provisioning["configs"] = remap(list(provisioning.get("configs") or []), fresh["configs"], "host_path")
    provisioning["extra_configs"] = remap(list(provisioning.get("extra_configs") or []), fresh["extra_configs"], "host_path")
    provisioning["extra_dirs"] = remap(list(provisioning.get("extra_dirs") or []), fresh["extra_dirs"], "host_dir")
    by_name = {item.get("name"): item for item in fresh["extras"]}
    provisioning["extras"] = [by_name.get(item.get("name"), item) for item in (provisioning.get("extras") or [])]
    by_plugin = {item.get("name"): item for item in fresh["plugins"]}
    provisioning["plugins"] = [by_plugin.get(item.get("name"), item) for item in (provisioning.get("plugins") or [])]
    return provisioning


def apply_guest_customizations(
    *,
    image: str | Path,
    mac_address: str | None = None,
    sync_netplan_mac: bool = False,
    netplan_file: str = "/etc/netplan/00-installer-config.yaml",
    netplan_iface: str = "enp1s0",
    netplan_dhcp6: bool = False,
    netplan_optional: bool = True,
    sudoers_nopasswd: list[str] | None = None,
    reset_machine_id: bool = False,
    hostname: str | None = None,
    enable_serial_console: bool = False,
    write_files: list[str] | None = None,
    write_texts: list[str] | None = None,
    provisioning: dict[str, Any] | None = None,
    sudo: bool = False,
    dry_run: bool = False,
) -> list[str]:
    """Apply offline guest filesystem changes using virt-customize.

    The VM must be shut off. For normal ``clone --start``, vmfleet applies
    these changes before the domain is defined or booted. Provisioning recipes
    install packages first, create config parent directories, upload configs,
    then run zsh/default-shell, explicitly selected extras, and optional Oh My Zsh plugins.
    """
    sudoers_nopasswd = sudoers_nopasswd or []
    write_files = write_files or []
    write_texts = write_texts or []
    provisioning = provisioning or {}

    packages = list(provisioning.get("packages") or [])
    provision_configs = list(provisioning.get("configs") or [])
    extra_configs = list(provisioning.get("extra_configs") or [])
    extra_dirs = list(provisioning.get("extra_dirs") or [])
    extras = list(provisioning.get("extras") or [])
    plugins = list(provisioning.get("plugins") or [])
    openclaw_extras = bool(provisioning.get("openclaw_extras", False))
    openclaw_github_token_file = provisioning.get("openclaw_github_token_file")
    guest_user = provisioning.get("guest_user") or None
    guest_home = str(provisioning.get("guest_home") or "")
    make_default_shell_zsh = bool(provisioning.get("make_default_shell_zsh", False))

    needs_guest_user = bool(
        guest_user
        or provision_configs
        or extra_configs
        or extra_dirs
        or extras
        or plugins
        or make_default_shell_zsh
        or openclaw_extras
    )
    if needs_guest_user and not dry_run:
        chosen = resolve_guest_user_for_image(
            image,
            requested=guest_user,
            sudoers=sudoers_nopasswd,
            sudo=sudo,
        )
        if chosen != guest_user:
            provisioning = reload_provisioning_for_user(provisioning, chosen)
            guest_user = provisioning.get("guest_user") or chosen
            guest_home = str(provisioning.get("guest_home") or f"/home/{chosen}")
            provision_configs = list(provisioning.get("configs") or [])
            extra_configs = list(provisioning.get("extra_configs") or [])
            extra_dirs = list(provisioning.get("extra_dirs") or [])
            extras = list(provisioning.get("extras") or [])
            plugins = list(provisioning.get("plugins") or [])

    actions: list[str] = []
    uploads: list[tuple[Path, str, str, str | None]] = []
    pre_upload_commands: list[str] = []
    post_upload_commands: list[str] = []
    temp_paths: list[Path] = []

    if reset_machine_id:
        # Empty /etc/machine-id so systemd creates a unique one on next boot.
        # Ordering matters: cloud-init clean --machine-id can remove the file,
        # but systemd requires /etc/machine-id to exist if /etc is read-only
        # during early boot. Therefore cloud-init cleanup runs first, and the
        # final commands guarantee an empty root-owned /etc/machine-id exists.
        pre_upload_commands.extend([
            "cloud-init clean --logs --machine-id || true",
            "rm -f /var/lib/dbus/machine-id",
            "touch /etc/machine-id",
            "truncate -s 0 /etc/machine-id",
            "chown root:root /etc/machine-id",
            "chmod 0644 /etc/machine-id",
        ])
        actions.append("reset guest machine-id / DHCP identity for next boot")

    if hostname:
        hostname = validate_hostname(hostname)
        tmp = write_temp_upload_file((hostname + "\n").encode("utf-8"), prefix="vmfleet-hostname-")
        temp_paths.append(tmp)
        uploads.append((tmp, "/etc/hostname", "0644", "root:root"))
        host_entry = hostname.split(".", 1)[0]
        pre_upload_commands.append(
            "sh -c "
            + shell_quote(
                "if grep -qE '^127\\.0\\.1\\.1[[:space:]]' /etc/hosts; then "
                + "sed -i "
                + shell_quote("s/^127\\\\.0\\\\.1\\\\.1.*/127.0.1.1 " + host_entry + " " + hostname + "/")
                + " /etc/hosts; "
                + "else printf '\\n127.0.1.1 " + host_entry + " " + hostname + "\\n' >> /etc/hosts; fi"
            )
        )
        actions.append(f"set guest hostname to {hostname}")

    if enable_serial_console:
        post_upload_commands.append("systemctl enable serial-getty@ttyS0.service")
        actions.append("enable serial login getty on ttyS0")

    firefox_packages = {
        pkg.split("=", 1)[0].strip()
        for pkg in packages
        if pkg.split("=", 1)[0].strip() in {"firefox", "firefox-esr"}
    }
    if firefox_packages:
        pre_upload_commands.insert(0, firefox_mozilla_apt_install_command())
        actions.append("install Firefox from packages.mozilla.org (not the Ubuntu snap stub)")
        desktop = "firefox-esr.desktop" if "firefox-esr" in firefox_packages and "firefox" not in firefox_packages else "firefox.desktop"
        mimeapps = (
            "[Default Applications]\n"
            f"text/html={desktop}\n"
            f"x-scheme-handler/http={desktop}\n"
            f"x-scheme-handler/https={desktop}\n"
            f"x-scheme-handler/about={desktop}\n"
            f"x-scheme-handler/unknown={desktop}\n"
            f"application/xhtml+xml={desktop}\n"
        )
        mime_tmp = write_temp_upload_file(mimeapps.encode("utf-8"), prefix="vmfleet-mimeapps-")
        temp_paths.append(mime_tmp)
        uploads.append((mime_tmp, "/etc/xdg/mimeapps.list", "0644", "root:root"))
        if guest_user and guest_home:
            config_dir = f"{guest_home.rstrip('/')}/.config"
            xfce_dir = f"{config_dir}/xfce4"
            pre_upload_commands.append(
                f"install -d -m 0755 -o {shell_quote(guest_user)} -g {shell_quote(guest_user)} "
                f"{shell_quote(config_dir)} {shell_quote(xfce_dir)}"
            )
            uploads.append(
                (mime_tmp, f"{config_dir}/mimeapps.list", "0644", f"{guest_user}:{guest_user}")
            )
            helpers_tmp = write_temp_upload_file(b"WebBrowser=firefox\n", prefix="vmfleet-xfce-helpers-")
            temp_paths.append(helpers_tmp)
            uploads.append(
                (helpers_tmp, f"{xfce_dir}/helpers.rc", "0644", f"{guest_user}:{guest_user}")
            )
        post_upload_commands.append(
            "sh -c 'if [ -x /usr/bin/firefox ]; then "
            "update-alternatives --install /usr/bin/x-www-browser x-www-browser /usr/bin/firefox 200 || true; "
            "update-alternatives --set x-www-browser /usr/bin/firefox || true; fi'"
        )
        actions.append("set Firefox as the default web browser")

    gh_requested = any(pkg.split("=", 1)[0].strip() == "gh" for pkg in packages)
    if gh_requested:
        pre_upload_commands.insert(0, github_cli_apt_install_command())
        actions.append("install GitHub CLI (gh) from cli.github.com")

    if sync_netplan_mac:
        if not mac_address:
            die("cannot sync netplan MAC because no MAC address was available")
        guest_path = validate_guest_path(netplan_file)
        content = build_netplan_for_mac(
            mac_address,
            iface=netplan_iface,
            dhcp6=netplan_dhcp6,
            optional=netplan_optional,
        ).encode("utf-8")
        tmp = write_temp_upload_file(content, prefix="vmfleet-netplan-")
        temp_paths.append(tmp)
        uploads.append((tmp, guest_path, "0644", None))
        actions.append(f"netplan {guest_path} -> mac {mac_address}")

    for user in sudoers_nopasswd:
        user = validate_linux_username(user)
        guest_path = f"/etc/sudoers.d/{user}"
        content = f"{user} ALL=(ALL) NOPASSWD:ALL\n".encode("utf-8")
        tmp = write_temp_upload_file(content, prefix=f"vmfleet-sudoers-{user}-")
        temp_paths.append(tmp)
        uploads.append((tmp, guest_path, "0440", "root:root"))
        actions.append(f"sudoers nopasswd for {user}")

    for spec in write_files:
        guest_path, host_path = parse_guest_write_file(spec)
        uploads.append((Path(host_path), guest_path, "0644", None))
        actions.append(f"upload {host_path} -> {guest_path}")

    for spec in write_texts:
        guest_path, content = parse_guest_write_text(spec)
        tmp = write_temp_upload_file(
            (content + "\n").encode("utf-8"),
            prefix="vmfleet-write-text-",
        )
        temp_paths.append(tmp)
        uploads.append((tmp, guest_path, "0644", None))
        actions.append(f"write text -> {guest_path}")

    if packages:
        actions.append("install packages: " + ", ".join(packages))

    config_parents: set[str] = set()
    for item in provision_configs:
        guest_path = validate_guest_path(str(item["guest_path"]))
        host_path = Path(str(item["host_path"]))
        if not guest_user:
            die("--install-configs requires [guest] user = NAME or --guest-user NAME")
        parent = str(Path(guest_path).parent)
        if parent not in config_parents:
            config_parents.add(parent)
            pre_upload_commands.append(
                f"install -d -m 0755 -o {shell_quote(guest_user)} -g {shell_quote(guest_user)} {shell_quote(parent)}"
            )
        uploads.append((host_path, guest_path, "0644", f"{guest_user}:{guest_user}"))
        actions.append(f"install config {host_path} -> {guest_path}")

    host_gitconfig = Path.home() / ".gitconfig"
    if guest_user and guest_home:
        gitconfig_dest = f"{guest_home.rstrip('/')}/.gitconfig"
        already_gitconfig = any(
            str(item.get("guest_path")) == gitconfig_dest for item in provision_configs
        ) or any(guest_path == gitconfig_dest for _host, guest_path, _mode, _owner in uploads)
        if host_gitconfig.is_file():
            if not already_gitconfig:
                parent = str(Path(gitconfig_dest).parent)
                if parent not in config_parents:
                    config_parents.add(parent)
                    pre_upload_commands.append(
                        f"install -d -m 0755 -o {shell_quote(guest_user)} -g {shell_quote(guest_user)} {shell_quote(parent)}"
                    )
                uploads.append((host_gitconfig, gitconfig_dest, "0644", f"{guest_user}:{guest_user}"))
                actions.append(f"copy host ~/.gitconfig -> {gitconfig_dest}")
        elif not already_gitconfig:
            print("note: no host ~/.gitconfig; guest gitconfig not copied")

    for item in extra_configs:
        guest_path = validate_guest_path(str(item["guest_path"]))
        host_path = Path(str(item["host_path"]))
        if not guest_user:
            die("--install-extras [extra-configs] requires [guest] user = NAME or --guest-user NAME")
        parent = str(Path(guest_path).parent)
        if parent not in config_parents:
            config_parents.add(parent)
            pre_upload_commands.append(
                f"install -d -m 0755 -o {shell_quote(guest_user)} -g {shell_quote(guest_user)} {shell_quote(parent)}"
            )

        upload_path = host_path
        openclaw_action = None
        if Path(guest_path).name == ".zshrc":
            if not guest_home:
                die("--openclaw-extras requires [guest] home = /home/{user}")
            upload_path, openclaw_action = maybe_patch_zshrc_for_openclaw(
                host_path,
                guest_home=guest_home,
                openclaw_extras=openclaw_extras,
            )
            if upload_path != host_path:
                temp_paths.append(upload_path)
        uploads.append((upload_path, guest_path, "0644", f"{guest_user}:{guest_user}"))
        actions.append(f"install extra config {host_path} -> {guest_path}")
        if openclaw_action:
            actions.append(openclaw_action)

    for item in extra_dirs:
        guest_dir = validate_guest_path(str(item["guest_dir"]))
        host_dir = Path(str(item["host_dir"]))
        if not guest_user:
            die("--install-extras [extra-dirs] requires [guest] user = NAME or --guest-user NAME")
        archive = make_directory_contents_archive(
            host_dir,
            prefix=f"vmfleet-extra-dir-{host_dir.name}-",
        )
        temp_paths.append(archive)
        guest_archive = f"/tmp/vmfleet-extra-dir-{Path(guest_dir).name}.tar.gz"
        uploads.append((archive, guest_archive, "0644", None))
        post_upload_commands.append(
            f"install -d -m 0755 -o {shell_quote(guest_user)} -g {shell_quote(guest_user)} {shell_quote(guest_dir)}"
        )
        post_upload_commands.append(
            f"tar -xzf {shell_quote(guest_archive)} -C {shell_quote(guest_dir)}"
        )
        post_upload_commands.append(
            f"chown -R {shell_quote(guest_user)}:{shell_quote(guest_user)} {shell_quote(guest_dir)}"
        )
        post_upload_commands.append(f"rm -f {shell_quote(guest_archive)}")
        actions.append(f"install extra directory {host_dir} -> {guest_dir}")

    if make_default_shell_zsh:
        assert guest_user  # resolve_provisioning_request validates this.
        post_upload_commands.append(
            f'zsh_path="$(command -v zsh)" && test -n "$zsh_path" && usermod -s "$zsh_path" {shell_quote(guest_user)}'
        )
        actions.append(f"set default shell for {guest_user} to zsh")

    for extra in extras:
        name = str(extra["name"])
        command = str(extra["command"])
        post_upload_commands.append(command)
        actions.append(f"run extra: {name}")

    # Plugins are part of --install-extras. They are uploaded as tarballs, then
    # extracted *after* extras so the Oh My Zsh installer can create its custom
    # plugin directory first.
    if plugins:
        if not guest_user:
            die("[plugins] requires a guest user")
        for plugin in plugins:
            archive = make_plugin_archive(plugin)
            temp_paths.append(archive)
            plugin_name = str(plugin["name"])
            if not guest_home:
                die("[plugins] requires [guest] home = /home/{user}")
            plugin_root = f"{guest_home}/.oh-my-zsh/custom/plugins"
            guest_archive = f"/tmp/vmfleet-{plugin_name}.tar.gz"
            uploads.append((archive, guest_archive, "0644", None))
            post_upload_commands.append(
                f"install -d -m 0755 -o {shell_quote(guest_user)} -g {shell_quote(guest_user)} {shell_quote(plugin_root)}"
            )
            post_upload_commands.append(
                f"tar -xzf {shell_quote(guest_archive)} -C {shell_quote(plugin_root)}"
            )
            post_upload_commands.append(
                f"chown -R {shell_quote(guest_user)}:{shell_quote(guest_user)} {shell_quote(plugin_root)}/{shell_quote(plugin_name)}"
            )
            post_upload_commands.append(f"rm -f {shell_quote(guest_archive)}")
            actions.append(f"install Oh My Zsh plugin {plugin_name} -> {plugin_root}/{plugin_name}")

    if openclaw_extras:
        if not guest_user or not guest_home:
            die("--openclaw-extras requires a guest user and [guest] home")
        config_dir = f"{guest_home.rstrip('/')}/.config/openclaw"
        pre_upload_commands.append(
            f"install -d -m 0700 -o {shell_quote(guest_user)} -g {shell_quote(guest_user)} {shell_quote(config_dir)}"
        )
        actions.append(f"create {config_dir}")
        host_cfg = operator_openclaw_config_dir()
        if host_cfg.is_dir():
            archive = make_directory_contents_archive(
                host_cfg,
                prefix="vmfleet-openclaw-config-",
            )
            temp_paths.append(archive)
            guest_archive = "/tmp/vmfleet-openclaw-config.tar.gz"
            uploads.append((archive, guest_archive, "0644", None))
            post_upload_commands.append(
                f"tar -xzf {shell_quote(guest_archive)} -C {shell_quote(config_dir)}"
            )
            post_upload_commands.append(
                f"chown -R {shell_quote(guest_user)}:{shell_quote(guest_user)} {shell_quote(config_dir)}"
            )
            post_upload_commands.append(f"chmod 0700 {shell_quote(config_dir)}")
            post_upload_commands.append(f"rm -f {shell_quote(guest_archive)}")
            actions.append(f"copy host {host_cfg} -> {config_dir}")
        else:
            print(f"note: no host OpenClaw config dir at {host_cfg}; not copied")
        token_src = resolve_openclaw_github_token_file(
            str(openclaw_github_token_file) if openclaw_github_token_file else None
        )
        token_dest = f"{config_dir}/github_token"
        if token_src:
            token_tmp = "/tmp/vmfleet-github-token"
            uploads.append((token_src, token_tmp, "0600", None))
            post_upload_commands.append(
                f"install -m 0600 -o {shell_quote(guest_user)} -g {shell_quote(guest_user)} "
                f"{shell_quote(token_tmp)} {shell_quote(token_dest)}"
            )
            post_upload_commands.append(f"rm -f {shell_quote(token_tmp)}")
            actions.append(f"copy host GitHub token to {token_dest}")
        elif host_cfg.is_dir() and (host_cfg / "github_token").is_file():
            post_upload_commands.append(f"chmod 0600 {shell_quote(token_dest)} || true")
            actions.append(f"keep github_token from copied OpenClaw config at {token_dest}")
        else:
            die(
                "--openclaw-extras needs a host GitHub token.\n"
                f"  looked for: {operator_home() / '.config/openclaw/github_token'}\n"
                "  or pass --openclaw-github-token-file PATH"
            )
        post_upload_commands.append(f"test -s {shell_quote(token_dest)}")
        if gh_requested:
            auth = (
                "if [ -s \"$HOME/.config/openclaw/github_token\" ]; then "
                "gh auth login --hostname github.com --with-token < \"$HOME/.config/openclaw/github_token\" || true; "
                "fi"
            )
            post_upload_commands.append(
                f"su - {shell_quote(guest_user)} -s /bin/bash -c {shell_quote(auth)}"
            )
            actions.append(f"gh auth login for {guest_user} from github_token")
        post_upload_commands.append(openclaw_nvm_install_command(guest_user))
        post_upload_commands.append(openclaw_nvm_shell_rc_command(guest_user))
        actions.append(
            f"install nvm {NVM_INSTALL_VERSION}, Node {NVM_NODE_VERSION}, and openclaw@latest for {guest_user}"
        )
        actions.append("source nvm from guest .zshrc/.zprofile/.bashrc")

    if guest_user and guest_home:
        cache_dir = f"{guest_home.rstrip('/')}/.cache"
        post_upload_commands.append(
            f"install -d -m 0700 -o {shell_quote(guest_user)} -g {shell_quote(guest_user)} {shell_quote(cache_dir)}"
        )
        post_upload_commands.append(f"chmod go-w {shell_quote(cache_dir)}")
        post_upload_commands.append(f"chmod 0700 {shell_quote(cache_dir)}")
        post_upload_commands.append(
            f"chown {shell_quote(guest_user)}:{shell_quote(guest_user)} {shell_quote(cache_dir)}"
        )
        actions.append(f"lock down {cache_dir} to mode 0700")

    if not uploads and not pre_upload_commands and not post_upload_commands and not packages:
        return []

    require_tool("virt-customize")
    cmd = ["virt-customize"]
    # Package installation, extras, and OpenClaw nvm/npm install need guest network.
    if packages or extras or openclaw_extras:
        cmd.append("--network")
    cmd += ["-a", str(image)]

    # virt-customize applies operations in CLI order. Keep packages first so
    # zsh is present before changing a login shell or running oh-my-zsh.
    apt_packages = [
        pkg for pkg in packages
        if pkg.split("=", 1)[0].strip() not in {"firefox", "firefox-esr", "gh"}
    ]
    if apt_packages:
        cmd += ["--install", ",".join(apt_packages)]

    for command in pre_upload_commands:
        cmd += ["--run-command", command]

    for host_path, guest_path, mode, owner in uploads:
        cmd += ["--upload", f"{host_path}:{guest_path}"]
        if owner:
            cmd += ["--run-command", f"chown {shell_quote(owner.split(':', 1)[0])}:{shell_quote(owner.split(':', 1)[1])} {shell_quote(guest_path)}"]
        cmd += ["--chmod", f"{mode}:{guest_path}"]

    for command in post_upload_commands:
        cmd += ["--run-command", command]

    try:
        run(cmd, sudo=sudo, dry_run=dry_run)
    finally:
        for tmp in temp_paths:
            try:
                tmp.unlink()
            except FileNotFoundError:
                pass

    return actions


def sanitize_domain_piece(text: str, *, max_len: int = 48) -> str:
    """Turn an ISO filename stem into a conservative libvirt domain-name piece."""
    out = []
    last_dash = False
    for ch in text.lower():
        if ch.isalnum() or ch in {"_", "."}:
            out.append(ch)
            last_dash = False
        else:
            if not last_dash:
                out.append("-")
                last_dash = True
    name = "".join(out).strip("-._")
    if not name:
        name = "installer"
    return name[:max_len].strip("-._") or "installer"


def next_installer_index(state: dict[str, Any], profile: str) -> int:
    pst = state.setdefault("profiles", {}).setdefault(profile, {})
    n = int(pst.get("next_installer_index", 1))
    pst["next_installer_index"] = n + 1
    return n


def last_iso_installer_name(state: dict[str, Any], profile: str) -> str | None:
    names = [
        str(c.get("name"))
        for c in state.get("clones", [])
        if c.get("profile") == profile and c.get("kind") == "iso-installer" and c.get("name")
    ]
    return names[-1] if names else None


def remove_children(parent: ET.Element, tag: str) -> None:
    for child in list(parent.findall(tag)):
        parent.remove(child)


def find_primary_disk(devices: ET.Element) -> ET.Element | None:
    for disk in devices.findall("disk"):
        if disk.get("device") == "disk":
            return disk
    return None


def render_installer_xml(
    *,
    template_xml: str,
    out_xml: str,
    vm_name: str,
    disk_image: str,
    iso_image: str,
    memory_mib: int,
    vcpus: int,
    network: str | None,
) -> None:
    """Render a libvirt XML that boots a fresh disk from an installer ISO.

    This intentionally reuses the profile's stored template as the hardware
    skeleton, but removes identity-specific pieces and adds/updates a CD-ROM
    device. Boot order is CD-ROM first, hard disk second.
    """
    tree = ET.parse(template_xml)
    root = tree.getroot()

    xml_find_or_make(root, "name").text = vm_name

    # Avoid duplicate identity/NVRAM state from whatever VM provided the template.
    remove_child(root, "uuid")
    os_node = xml_find_or_make(root, "os")
    remove_child(os_node, "nvram")

    # Prefer ISO first, then disk. Remove old boot entries so template state does
    # not fight the installer boot path.
    remove_children(os_node, "boot")
    ET.SubElement(os_node, "boot", {"dev": "cdrom"})
    ET.SubElement(os_node, "boot", {"dev": "hd"})

    for tag in ("memory", "currentMemory"):
        node = xml_find_or_make(root, tag)
        node.set("unit", "MiB")
        node.text = str(memory_mib)

    vcpu_node = xml_find_or_make(root, "vcpu")
    vcpu_node.text = str(vcpus)

    devices = root.find("devices")
    if devices is None:
        die("template XML has no <devices> section")

    disk = find_primary_disk(devices)
    if disk is None:
        die("template XML has no <disk device='disk'> entry")

    disk.set("type", "file")
    disk.set("device", "disk")
    driver = disk.find("driver")
    if driver is None:
        driver = ET.SubElement(disk, "driver")
    driver.set("name", "qemu")
    driver.set("type", "qcow2")

    source = disk.find("source")
    if source is None:
        source = ET.SubElement(disk, "source")
    source.attrib.clear()
    source.set("file", disk_image)

    # Add or update an installer CD-ROM.
    cdrom = None
    for candidate in devices.findall("disk"):
        if candidate.get("device") == "cdrom":
            cdrom = candidate
            break
    if cdrom is None:
        cdrom = ET.SubElement(devices, "disk", {"type": "file", "device": "cdrom"})
    else:
        cdrom.set("type", "file")
        cdrom.set("device", "cdrom")

    cd_driver = cdrom.find("driver")
    if cd_driver is None:
        cd_driver = ET.SubElement(cdrom, "driver")
    cd_driver.set("name", "qemu")
    cd_driver.set("type", "raw")

    cd_source = cdrom.find("source")
    if cd_source is None:
        cd_source = ET.SubElement(cdrom, "source")
    cd_source.attrib.clear()
    cd_source.set("file", iso_image)

    cd_target = cdrom.find("target")
    if cd_target is None:
        cd_target = ET.SubElement(cdrom, "target")
        cd_target.set("dev", "sda")
        cd_target.set("bus", "sata")
    else:
        if not cd_target.get("dev"):
            cd_target.set("dev", "sda")
        if not cd_target.get("bus"):
            cd_target.set("bus", "sata")

    if cdrom.find("readonly") is None:
        ET.SubElement(cdrom, "readonly")

    if network:
        for interface in devices.findall("interface"):
            remove_child(interface, "mac")
            source = interface.find("source")
            if source is None:
                source = ET.SubElement(interface, "source")
            source.attrib.clear()
            source.set("network", network)
            break

    ET.indent(tree, space="  ")
    Path(out_xml).parent.mkdir(parents=True, exist_ok=True)
    tree.write(out_xml, encoding="utf-8", xml_declaration=True)


def sanitize_template_xml(*, src_xml: str | Path, out_xml: str | Path) -> None:
    """Prepare a libvirt domain XML to be stored as a reusable clone template.

    The main cleanup for an installed-OS template is to remove any installer
    CD-ROM devices and force normal disk boot. UUID/NVRAM and MAC cleanup also
    help avoid carrying over identity from the source domain.
    """
    tree = ET.parse(src_xml)
    root = tree.getroot()

    remove_child(root, "uuid")
    os_node = root.find("os")
    if os_node is not None:
        remove_child(os_node, "nvram")
        for boot in list(os_node.findall("boot")):
            os_node.remove(boot)
        ET.SubElement(os_node, "boot", {"dev": "hd"})

    devices = root.find("devices")
    if devices is not None:
        for disk in list(devices.findall("disk")):
            if disk.get("device") == "cdrom":
                devices.remove(disk)
        for interface in devices.findall("interface"):
            remove_child(interface, "mac")

    ET.indent(tree, space="  ")
    Path(out_xml).parent.mkdir(parents=True, exist_ok=True)
    tree.write(out_xml, encoding="utf-8", xml_declaration=True)


def cmd_iso_init(args: argparse.Namespace) -> None:
    """Create a brand-new profile shell and launch an ISO installer for it.

    This is a bootstrap workflow: borrow hardware defaults and a libvirt XML
    template from an existing profile, but create the installer VM under a new
    target profile name. After the guest OS is installed, run finalize-init to
    convert the installer disk into the target profile's first tracked base.
    """
    ensure_dirs()
    require_tool("qemu-img")
    if args.define or args.start:
        require_tool("virsh")

    pf = profile_file(args.profile)
    if pf.exists() and not args.force:
        die(f"profile already exists: {pf} (use --force to overwrite)")

    template_data = load_template_profile(args.template_profile)
    state = load_state()

    iso_arg = args.iso or str(DEFAULT_ISO_DIR / PROFILE_ISO_ALIASES.get(args.profile, f"{args.profile}.iso"))
    iso_path = ensure_iso(iso_arg, dry_run=args.dry_run)
    template_bid, template_base = current_base(template_data, args.template_base)
    template_xml = getattr(args, "template_xml", None) or template_base.get("template_xml")
    if not template_xml or not Path(template_xml).exists():
        die(
            "template XML is missing; iso-init needs a hardware template from the template profile\n"
            f"  template profile: {args.template_profile}\n"
            f"  template base:    {template_bid}\n"
            f"  path:             {template_xml}\n\n"
            "Fix with set-template on the template profile, or pass --template-xml /path/to/template.xml"
        )

    try:
        ET.parse(template_xml)
    except Exception as e:
        die(f"template XML could not be parsed: {template_xml}: {e}")

    image_dir = Path(abspath(args.image_dir or template_data["image_dir"]))
    xml_dir = Path(abspath(args.xml_dir or template_data["xml_dir"]))
    args.sudo = effective_sudo(bool(args.sudo), image_dir, xml_dir)
    ensure_dir_for_output(image_dir, sudo=args.sudo, dry_run=args.dry_run)
    ensure_dir_for_output(xml_dir, sudo=args.sudo, dry_run=args.dry_run)
    iso_path = stage_iso_for_qemu(iso_path, image_dir, sudo=args.sudo, dry_run=args.dry_run)

    if args.name:
        vm_name = args.name
    else:
        leftover = last_iso_installer_name(state, args.profile) if args.force else None
        if leftover:
            vm_name = leftover
            print(f"note: --force reusing installer VM {vm_name}")
        else:
            iso_piece = sanitize_domain_piece(Path(iso_path).stem)
            idx = next_installer_index(state, args.profile)
            prefix = sanitize_domain_piece(args.profile, max_len=24)
            if iso_piece == prefix:
                vm_name = f"{prefix}-{idx:02d}"
            else:
                vm_name = f"{prefix}-{iso_piece}-{idx:02d}"

    disk_image = Path(args.disk_image).expanduser().resolve() if args.disk_image else image_dir / f"{vm_name}.qcow2"
    xml_path = xml_dir / f"{vm_name}.xml"

    if shutil.which("virsh"):
        ensure_domain_absent(vm_name, sudo=args.sudo, dry_run=args.dry_run, force=args.force)
    if disk_image.exists() and not args.force:
        die(f"disk image already exists: {disk_image} (use --force to overwrite)")
    if xml_path.exists() and not args.force:
        die(f"xml already exists: {xml_path} (use --force to overwrite)")

    profile_data = {
        "profile": args.profile,
        "created_at": now_iso(),
        "name_prefix": args.name_prefix or args.profile,
        "image_dir": str(image_dir),
        "xml_dir": str(xml_dir),
        "memory_mib": resolve_new_vm_memory_mib(args.memory_mib, template_data.get("memory_mib")),
        "vcpus": int(args.vcpus or template_data["vcpus"]),
        "network": args.network if args.network is not None else template_data.get("network"),
        "base_readonly": not args.no_readonly_base,
        "current_base": None,
        "bases": {},
        "bootstrap": {
            "status": "pending-install",
            "template_profile": args.template_profile,
            "template_base": template_bid,
            "template_xml": template_xml,
            "installer_vm": vm_name,
            "installer_iso": iso_path,
            "installer_disk": str(disk_image),
            "installer_xml": str(xml_path),
            "suggested_base_id": args.base_id or Path(disk_image).stem,
        },
    }

    staged_dir = STATE_DIR / "staged-xml"
    staged_dir.mkdir(parents=True, exist_ok=True)
    staged_xml = staged_dir / f"{vm_name}.xml"

    if not args.dry_run:
        save_profile(args.profile, profile_data)
        render_installer_xml(
            template_xml=template_xml,
            out_xml=str(staged_xml),
            vm_name=vm_name,
            disk_image=str(disk_image),
            iso_image=iso_path,
            memory_mib=profile_data["memory_mib"],
            vcpus=profile_data["vcpus"],
            network=profile_data.get("network"),
        )
    else:
        print(f"$ save new bootstrap profile -> {pf}")
        print(f"$ render ISO installer XML -> {staged_xml}")

    created_disk = False
    installed_xml = False
    defined_ok = False
    try:
        run(["qemu-img", "create", "-f", "qcow2", str(disk_image), args.disk_size], sudo=args.sudo, dry_run=args.dry_run)
        created_disk = True

        install_file(staged_xml, xml_path, sudo=args.sudo, dry_run=args.dry_run)
        installed_xml = True

        if not args.dry_run:
            rec = {
                "created_at": now_iso(),
                "updated_at": now_iso(),
                "profile": args.profile,
                "name": vm_name,
                "kind": "iso-installer",
                "template_profile": args.template_profile,
                "base_id_for_template": template_bid,
                "template_xml": template_xml,
                "iso": iso_path,
                "disk_size": args.disk_size,
                "image": str(disk_image),
                "xml": str(xml_path),
                "defined": False,
                "started": False,
                "status": "disk-and-xml-created",
            }
            upsert_clone_record(state, rec)
            save_state(state)

        if args.define:
            run(["virsh", "define", str(xml_path)], sudo=args.sudo, dry_run=args.dry_run)
            defined_ok = True
            if not args.dry_run:
                rec["defined"] = True
                rec["updated_at"] = now_iso()
                rec["status"] = "defined"
                upsert_clone_record(state, rec)
                save_state(state)

        if args.start:
            if not args.define:
                print("note: --start usually expects --define first")
            ensure_libvirt_network(profile_data.get("network"), sudo=args.sudo, dry_run=args.dry_run)
            run(["virsh", "start", vm_name], sudo=args.sudo, dry_run=args.dry_run)
            if not args.dry_run:
                rec["started"] = True
                rec["updated_at"] = now_iso()
                rec["status"] = "started"
                upsert_clone_record(state, rec)
                save_state(state)
    except Exception as e:
        if defined_ok:
            print("later step failed after virsh define; leaving installer disk/domain in place")
        elif not args.keep:
            print("iso-init failed; removing partial files and bootstrap profile because --keep was not used")
            if installed_xml:
                remove_file(xml_path, sudo=args.sudo, dry_run=args.dry_run)
            if created_disk:
                remove_file(disk_image, sudo=args.sudo, dry_run=args.dry_run)
            if not args.dry_run:
                try:
                    profile_file(args.profile).unlink()
                except FileNotFoundError:
                    pass
        die(str(e))

    suggested_base_id = args.base_id or Path(disk_image).stem
    print()
    print(f"created bootstrap profile: {pf}")
    print(f"installer VM:              {vm_name}")
    print(f"iso:                       {iso_path}")
    print(f"disk:                      {disk_image}")
    print(f"xml:                       {xml_path}")
    print("boot:                      ISO first, disk second")
    print()
    print("After installing the OS and shutting the VM down, finalize the new profile with:")
    print(f"  vmfleet.py finalize-init {args.profile} --vm {vm_name} --base-id {shell_quote(suggested_base_id)} --sudo")


def cmd_finalize_init(args: argparse.Namespace) -> None:
    """Turn a completed iso-init installer VM into the profile's first base."""
    ensure_dirs()
    data = load_profile(args.profile)
    if data.get("bases") and not args.force:
        die(
            f"profile {args.profile!r} already has one or more bases; finalize-init is only for bootstrap profiles\n"
            "Use add-base or promote for normal ongoing lifecycle work, or re-run with --force if you really want to continue."
        )

    state = load_state()
    matches = [
        c for c in state.get("clones", [])
        if c.get("profile") == args.profile and c.get("kind") == "iso-installer"
    ]
    if args.vm:
        matches = [c for c in matches if c.get("name") == args.vm]
    if not matches:
        die(f"no iso-installer records found for profile {args.profile!r}")
    rec = matches[-1]

    vm_name = rec.get("name") or args.vm
    if not vm_name:
        die("could not determine installer VM name")

    disk_image = abspath(args.base_image or rec.get("image") or (Path(data["image_dir"]) / f"{vm_name}.qcow2"))
    if not Path(disk_image).exists():
        die(f"installer/base disk does not exist: {disk_image}")

    base_id = args.base_id or Path(disk_image).stem
    if base_id in data.setdefault("bases", {}) and not args.force:
        die(f"base id already exists in profile: {base_id} (use --force to overwrite)")

    staged_dir = STATE_DIR / "staged-templates"
    staged_dir.mkdir(parents=True, exist_ok=True)
    clean_template = staged_dir / f"{args.profile}-{base_id}.xml"

    if args.template_xml:
        source_template = require_existing_file(args.template_xml, "template XML")
        if not args.dry_run:
            sanitize_template_xml(src_xml=source_template, out_xml=str(clean_template))
    else:
        raw_template = staged_dir / f"{args.profile}-{base_id}-raw.xml"
        try:
            xml_text = capture(["virsh", "dumpxml", vm_name], sudo=args.sudo)
            if not args.dry_run:
                raw_template.write_text(xml_text, encoding="utf-8")
                sanitize_template_xml(src_xml=str(raw_template), out_xml=str(clean_template))
        except Exception:
            fallback = rec.get("xml")
            if not fallback or not Path(fallback).exists():
                die(
                    "could not obtain installer domain XML via virsh dumpxml, and no recorded XML path was available.\n"
                    "Pass --template-xml /path/to/cleaned-template.xml to continue."
                )
            source_template = require_existing_file(fallback, "installer XML")
            if not args.dry_run:
                sanitize_template_xml(src_xml=source_template, out_xml=str(clean_template))

    stored_template = str(clean_template)
    if not args.dry_run:
        stored_template = store_template_xml(profile=args.profile, base_id=base_id, template_xml=str(clean_template), sudo=False)

    read_only = bool(getattr(args, "chmod_readonly_base", False) or args.immutable_base)
    if read_only:
        protect_base_image(disk_image, sudo=args.sudo, dry_run=args.dry_run, immutable=args.immutable_base)

    if not args.dry_run:
        data["bases"][base_id] = {
            "id": base_id,
            "image": disk_image,
            "template_xml": stored_template,
            "source_template_xml": args.template_xml or rec.get("xml") or "",
            "created_at": now_iso(),
            "created_from_installer": vm_name,
            "note": args.note or f"initial base finalized from installer VM {vm_name}",
            "read_only": read_only,
            "immutable": bool(args.immutable_base),
        }
        if read_only:
            data["bases"][base_id]["locked_at"] = now_iso()
        data["current_base"] = base_id
        data.setdefault("bootstrap", {})["status"] = "finalized"
        data["bootstrap"]["finalized_at"] = now_iso()
        data["bootstrap"]["finalized_base_id"] = base_id
        save_profile(args.profile, data)

        rec["base_id"] = base_id
        rec["updated_at"] = now_iso()
        rec["status"] = "finalized-as-base"
        upsert_clone_record(state, rec)
        save_state(state)

    print(f"profile finalized: {args.profile}")
    print(f"current base:      {base_id}")
    print(f"base image:        {disk_image}")
    print(f"template XML:      {stored_template}")
    if read_only:
        print(f"base locked:       yes")


def cmd_iso(args: argparse.Namespace) -> None:
    """Create, define, and optionally start a fresh VM installer from an ISO."""
    ensure_dirs()
    require_tool("qemu-img")
    if args.define or args.start:
        require_tool("virsh")

    data = load_profile(args.profile)
    state = load_state()

    iso_path = ensure_iso(args.iso, dry_run=args.dry_run)
    bid, base = current_base(data, args.base)
    template_xml = args.template_xml or base.get("template_xml")
    if not template_xml or not Path(template_xml).exists():
        die(
            "template XML is missing; ISO installs need a hardware template:\n"
            f"  profile: {args.profile}\n"
            f"  base:    {bid}\n"
            f"  path:    {template_xml}\n\n"
            "Fix with set-template or pass --template-xml /path/to/template.xml"
        )

    try:
        ET.parse(template_xml)
    except Exception as e:
        die(f"template XML could not be parsed: {template_xml}: {e}")

    image_dir = Path(args.image_dir or data["image_dir"])
    xml_dir = Path(args.xml_dir or data["xml_dir"])
    args.sudo = effective_sudo(bool(args.sudo), image_dir, xml_dir)
    ensure_dir_for_output(image_dir, sudo=args.sudo, dry_run=args.dry_run)
    ensure_dir_for_output(xml_dir, sudo=args.sudo, dry_run=args.dry_run)
    iso_path = stage_iso_for_qemu(iso_path, image_dir, sudo=args.sudo, dry_run=args.dry_run)

    if args.name:
        vm_name = args.name
    else:
        iso_piece = sanitize_domain_piece(Path(iso_path).stem)
        idx = next_installer_index(state, args.profile)
        # Keep the default readable and collision-resistant without making the
        # libvirt name absurdly long.
        prefix = sanitize_domain_piece(args.profile, max_len=24)
        vm_name = f"{prefix}-{iso_piece}-{idx:02d}"

    disk_image = Path(args.disk_image).expanduser().resolve() if args.disk_image else image_dir / f"{vm_name}.qcow2"
    xml_path = xml_dir / f"{vm_name}.xml"

    if shutil.which("virsh"):
        ensure_domain_absent(vm_name, sudo=args.sudo, dry_run=args.dry_run, force=args.force)
    if disk_image.exists() and not args.force:
        die(f"disk image already exists: {disk_image} (use --force to overwrite)")
    if xml_path.exists() and not args.force:
        die(f"xml already exists: {xml_path} (use --force to overwrite)")

    staged_dir = STATE_DIR / "staged-xml"
    staged_dir.mkdir(parents=True, exist_ok=True)
    staged_xml = staged_dir / f"{vm_name}.xml"

    if not args.dry_run:
        render_installer_xml(
            template_xml=template_xml,
            out_xml=str(staged_xml),
            vm_name=vm_name,
            disk_image=str(disk_image),
            iso_image=iso_path,
            memory_mib=resolve_new_vm_memory_mib(args.memory_mib, data.get("memory_mib")),
            vcpus=int(args.vcpus or data["vcpus"]),
            network=args.network if args.network is not None else data.get("network"),
        )
    else:
        print(f"$ render ISO installer XML -> {staged_xml}")

    created_disk = False
    installed_xml = False
    defined_ok = False
    try:
        run(
            ["qemu-img", "create", "-f", "qcow2", str(disk_image), args.disk_size],
            sudo=args.sudo,
            dry_run=args.dry_run,
        )
        created_disk = True

        install_file(staged_xml, xml_path, sudo=args.sudo, dry_run=args.dry_run)
        installed_xml = True

        if not args.dry_run:
            rec = {
                "created_at": now_iso(),
                "updated_at": now_iso(),
                "profile": args.profile,
                "name": vm_name,
                "kind": "iso-installer",
                "base_id_for_template": bid,
                "template_xml": template_xml,
                "iso": iso_path,
                "disk_size": args.disk_size,
                "image": str(disk_image),
                "xml": str(xml_path),
                "defined": False,
                "started": False,
                "status": "disk-and-xml-created",
            }
            upsert_clone_record(state, rec)
            save_state(state)

        if args.define:
            run(["virsh", "define", str(xml_path)], sudo=args.sudo, dry_run=args.dry_run)
            defined_ok = True
            if not args.dry_run:
                rec["defined"] = True
                rec["updated_at"] = now_iso()
                rec["status"] = "defined"
                upsert_clone_record(state, rec)
                save_state(state)

        if args.start:
            if not args.define:
                print("note: --start usually expects --define first")
            ensure_libvirt_network(
                args.network if args.network is not None else data.get("network"),
                sudo=args.sudo,
                dry_run=args.dry_run,
            )
            run(["virsh", "start", vm_name], sudo=args.sudo, dry_run=args.dry_run)
            if not args.dry_run:
                rec["started"] = True
                rec["updated_at"] = now_iso()
                rec["status"] = "started"
                upsert_clone_record(state, rec)
                save_state(state)
    except Exception as e:
        if defined_ok:
            print("later step failed after virsh define; leaving installer disk/domain in place")
        elif not args.keep:
            print("ISO VM setup failed; removing partial files because --keep was not used")
            if installed_xml:
                remove_file(xml_path, sudo=args.sudo, dry_run=args.dry_run)
            if created_disk:
                remove_file(disk_image, sudo=args.sudo, dry_run=args.dry_run)
        die(str(e))

    print()
    print(f"installer VM: {vm_name}")
    print(f"iso:          {iso_path}")
    print(f"disk:         {disk_image}")
    print(f"xml:          {xml_path}")
    print("boot:         ISO first, disk second")


def cmd_init(args: argparse.Namespace) -> None:
    ensure_dirs()
    pf = profile_file(args.profile)
    if pf.exists() and not args.force:
        die(f"profile already exists: {pf} (use --force to overwrite)")

    base_id = args.base_id or Path(args.base_image).stem
    base_image = abspath(args.base_image)
    if not Path(base_image).exists():
        die(f"base image does not exist: {base_image}")

    template_xml = store_template_xml(
        profile=args.profile,
        base_id=base_id,
        template_xml=args.template_xml,
        sudo=args.sudo,
    )

    # QEMU/libvirt can need write/open locks on backing files depending on the
    # setup, so do not chmod bases read-only by default.  The base is protected
    # by vmfleet policy/state, not filesystem mode.  Users can opt in to chmod
    # with --chmod-readonly-base if it works on their setup.
    read_only = bool(getattr(args, "chmod_readonly_base", False) or args.immutable_base)
    if read_only:
        protect_base_image(base_image, sudo=args.sudo, immutable=args.immutable_base)

    data = {
        "profile": args.profile,
        "created_at": now_iso(),
        "name_prefix": args.name_prefix,
        "image_dir": abspath(args.image_dir),
        "xml_dir": abspath(args.xml_dir),
        "memory_mib": resolve_new_vm_memory_mib(args.memory_mib, None),
        "vcpus": args.vcpus,
        "network": args.network,
        "base_readonly": read_only,
        "enforce_filesystem_readonly": read_only,
        "current_base": base_id,
        "bases": {
            base_id: {
                "id": base_id,
                "image": base_image,
                "template_xml": template_xml,
                "source_template_xml": abspath(args.template_xml),
                "created_at": now_iso(),
                "note": args.note or "initial base",
                "read_only": read_only,
                "immutable": bool(args.immutable_base),
            }
        },
    }
    if read_only:
        data["bases"][base_id]["locked_at"] = now_iso()

    save_profile(args.profile, data)
    print(f"created profile: {pf}")
    print(f"current base: {base_id}")
    if read_only:
        print(f"base locked read-only: {base_image}")


def cmd_add_base(args: argparse.Namespace) -> None:
    ensure_dirs()
    data = load_profile(args.profile)

    if args.id in data.setdefault("bases", {}) and not args.force:
        die(f"base id already exists: {args.id} (use --force to overwrite)")

    image = abspath(args.image)
    if not Path(image).exists():
        die(f"base image does not exist: {image}")

    # If not specified, inherit the current base's stored template snapshot.
    template_xml = args.template_xml
    source_template_xml = None
    if not template_xml:
        _, cb = current_base(data, None)
        template_xml = cb.get("template_xml")
        source_template_xml = cb.get("source_template_xml") or template_xml
    if not template_xml:
        die("template XML not provided and could not inherit it from current base")

    stored_template_xml = store_template_xml(
        profile=args.profile,
        base_id=args.id,
        template_xml=template_xml,
        sudo=args.sudo,
    )

    read_only = bool(getattr(args, "chmod_readonly_base", False) or args.immutable_base)
    if read_only:
        protect_base_image(image, sudo=args.sudo, immutable=args.immutable_base)

    data["bases"][args.id] = {
        "id": args.id,
        "image": image,
        "template_xml": stored_template_xml,
        "source_template_xml": abspath(source_template_xml or template_xml),
        "created_at": now_iso(),
        "note": args.note or "",
        "read_only": read_only,
        "immutable": bool(args.immutable_base),
    }
    if read_only:
        data["bases"][args.id]["locked_at"] = now_iso()

    if args.make_current:
        data["current_base"] = args.id

    save_profile(args.profile, data)
    print(f"registered base {args.id}: {image}")
    if read_only:
        print(f"base locked read-only: {image}")
    if args.make_current:
        print(f"current base is now: {args.id}")


def cmd_profiles(args: argparse.Namespace) -> None:
    """List all vmfleet profiles."""
    ensure_dirs()
    state = load_state()
    clone_rows = state.get("clones", [])

    profile_paths = sorted(PROFILES_DIR.glob("*.json"))
    rows: list[dict[str, Any]] = []
    for pf in profile_paths:
        profile_name = pf.stem
        try:
            data = load_json(pf, {})
        except Exception as e:
            rows.append({
                "profile": profile_name,
                "current_base": f"ERROR: {e}",
                "bases": "?",
                "clones": "?",
                "installers": "?",
                "name_prefix": "",
                "image_dir": "",
            })
            continue

        bases = data.get("bases", {}) or {}
        normal_clones = [
            c for c in clone_rows
            if c.get("profile") == profile_name and c.get("kind", "clone") == "clone"
        ]
        installers = [
            c for c in clone_rows
            if c.get("profile") == profile_name and c.get("kind") == "iso-installer"
        ]

        rows.append({
            "profile": profile_name,
            "current_base": data.get("current_base") or "",
            "bases": len(bases),
            "clones": len(normal_clones),
            "installers": len(installers),
            "name_prefix": data.get("name_prefix") or "",
            "image_dir": data.get("image_dir") or "",
        })

    if args.json:
        print(json.dumps(rows, indent=2, sort_keys=True))
        return

    if not rows:
        print(f"no profiles found in {PROFILES_DIR}")
        return

    print(f"{'PROFILE':<24} {'CURRENT BASE':<28} {'BASES':>5} {'CLONES':>6} {'ISO':>4} {'NAME PREFIX':<24} IMAGE DIR")
    print("-" * 130)
    for r in rows:
        print(
            f"{r['profile']:<24} "
            f"{str(r['current_base']):<28} "
            f"{str(r['bases']):>5} "
            f"{str(r['clones']):>6} "
            f"{str(r['installers']):>4} "
            f"{str(r['name_prefix']):<24} "
            f"{r['image_dir']}"
        )


def cmd_bases(args: argparse.Namespace) -> None:
    data = load_profile(args.profile)
    cur = data.get("current_base")
    print(f"profile: {args.profile}")
    print(f"current_base: {cur}")
    print(f"filesystem readonly enforcement: {base_readonly_policy(data)}")
    print()
    print(f"{'CURRENT':<8} {'BASE ID':<28} {'RO':<3} {'MODE':<6} IMAGE")
    print("-" * 100)
    for bid, b in sorted(data.get("bases", {}).items()):
        marker = "*" if bid == cur else ""
        image = b.get("image", "")
        if image and Path(image).exists():
            ro = "yes" if is_readonly_file(image) else "no"
            mode = mode_string(image)
        else:
            ro = "?"
            mode = "?"
        print(f"{marker:<8} {bid:<28} {ro:<3} {mode:<6} {image}")


def cmd_set_current(args: argparse.Namespace) -> None:
    """Set the default/current base for future clones."""
    ensure_dirs()
    data = load_profile(args.profile)
    bases = data.get("bases", {}) or {}

    if args.base not in bases:
        die(f"base id not found in profile {args.profile!r}: {args.base}")

    old = data.get("current_base")
    if old == args.base:
        print(f"profile {args.profile}: current_base is already {args.base}")
        return

    data["current_base"] = args.base
    data.setdefault("current_base_history", []).append({
        "changed_at": now_iso(),
        "old_base": old,
        "new_base": args.base,
        "note": args.note or "",
    })
    save_profile(args.profile, data)

    print(f"profile:      {args.profile}")
    print(f"old current:  {old}")
    print(f"new current:  {args.base}")
    print()
    print("Future clones without --base will use this base.")


def cmd_clone(args: argparse.Namespace) -> None:
    ensure_dirs()
    require_tool("qemu-img")
    if args.define or args.start:
        require_tool("virsh")

    data = load_profile(args.profile)
    state = load_state()
    bid, base = current_base(data, args.base)

    if args.lock_base:
        protect_base_image(base["image"], sudo=args.sudo, dry_run=args.dry_run)
        mark_base_protected(base, read_only=True)
        if not args.dry_run:
            save_profile(args.profile, data)

    # Do not require chmod-level read-only bases by default.  Some libvirt/QEMU
    # configurations need write/open locks on backing files even when the base
    # should not be mutated.  If someone explicitly enables filesystem
    # enforcement, keep the old safety check.
    if base_readonly_policy(data):
        verify_base_is_readonly(args.profile, bid, base)

    template_xml = base.get("template_xml")
    if not template_xml or not Path(template_xml).exists():
        die(
            "template XML is missing for this base, refusing to create a partial clone:\n"
            f"  profile: {args.profile}\n"
            f"  base:    {bid}\n"
            f"  path:    {template_xml}\n\n"
            "Fix the profile with:\n"
            f"  vmfleet.py set-template {args.profile} --base {bid} --template-xml /absolute/path/to/template.xml\n"
        )

    # Parse now so XML errors are caught before qemu-img creates the clone disk.
    try:
        ET.parse(template_xml)
    except Exception as e:
        die(
            "template XML could not be parsed, refusing to create a partial clone:\n"
            f"  path: {template_xml}\n"
            f"  error: {e}"
        )

    image_dir = Path(data["image_dir"])
    xml_dir = Path(data["xml_dir"])
    args.sudo = effective_sudo(bool(args.sudo), image_dir, xml_dir)
    ensure_dir_for_output(image_dir, sudo=args.sudo, dry_run=args.dry_run)
    ensure_dir_for_output(xml_dir, sudo=args.sudo, dry_run=args.dry_run)

    idx = None
    if args.name:
        vm_name = args.name
    else:
        idx = next_index(state, args.profile)
        vm_name = f"{data['name_prefix']}-{bid}-{idx:02d}"

    clone_note = collect_clone_note(args, vm_name=vm_name, base_id=bid)
    provisioning = resolve_provisioning_request(args)

    image_path = image_dir / f"{vm_name}.qcow2"
    xml_path = xml_dir / f"{vm_name}.xml"

    if image_path.exists() and not args.force:
        die(f"image already exists: {image_path} (use --force to overwrite)")
    if xml_path.exists() and not args.force:
        die(f"xml already exists: {xml_path} (use --force to overwrite)")

    base_image = base["image"]
    if not Path(base_image).exists():
        die(f"base image does not exist: {base_image}")

    staged_dir = STATE_DIR / "staged-xml"
    staged_dir.mkdir(parents=True, exist_ok=True)
    staged_xml = staged_dir / f"{vm_name}.xml"

    # For --sync-netplan-mac, generate the MAC on the host and place that exact
    # MAC in both the clone XML and the guest netplan file before first boot.
    clone_mac = generate_libvirt_mac() if args.sync_netplan_mac else None

    if not args.dry_run:
        # Render to a user-writable staging path first. This catches XML/rendering
        # failures before creating the qcow2, and avoids permission errors when
        # the final XML destination is /etc/libvirt/qemu.
        render_libvirt_xml(
            template_xml=template_xml,
            out_xml=str(staged_xml),
            vm_name=vm_name,
            disk_image=str(image_path),
            memory_mib=resolve_new_vm_memory_mib(args.memory_mib, data.get("memory_mib")),
            vcpus=int(args.vcpus or data["vcpus"]),
            network=args.network if args.network is not None else data.get("network"),
            mac_address=clone_mac,
            enable_serial_console=args.enable_serial_console,
        )
    else:
        print(f"$ render XML -> {staged_xml}")

    customization_actions: list[str] = []
    created_image = False
    try:
        run(
            [
                "qemu-img",
                "create",
                "-f",
                "qcow2",
                "-F",
                "qcow2",
                "-b",
                base_image,
                str(image_path),
            ],
            sudo=args.sudo,
            dry_run=args.dry_run,
        )
        created_image = True

        install_file(staged_xml, xml_path, sudo=args.sudo, dry_run=args.dry_run)

        customization_actions = apply_guest_customizations(
            image=image_path,
            mac_address=clone_mac,
            sync_netplan_mac=args.sync_netplan_mac,
            netplan_file=args.netplan_file,
            netplan_iface=args.netplan_iface,
            netplan_dhcp6=args.dhcp6,
            netplan_optional=not args.netplan_required,
            sudoers_nopasswd=args.sudoers_nopasswd or [],
            reset_machine_id=args.reset_machine_id,
            hostname=args.hostname,
            enable_serial_console=args.enable_serial_console,
            write_files=args.write_file or [],
            write_texts=args.write_text or [],
            provisioning=provisioning,
            sudo=args.sudo,
            dry_run=args.dry_run,
        )
        if args.enable_serial_console:
            customization_actions.append("enable libvirt serial console device ttyS0")
    except Exception as e:
        # Avoid leaving a half-created clone image/XML when later setup fails.
        # The XML is only a staged definition at this point: virsh define has
        # not run yet, so deleting it cannot undefine a working guest.
        if not args.keep:
            if created_image:
                print("clone setup failed; removing partial qcow2 image because --keep was not used")
                remove_file(image_path, sudo=args.sudo, dry_run=args.dry_run)
            if xml_path.exists() or args.dry_run:
                print("clone setup failed; removing partial XML because --keep was not used")
                remove_file(xml_path, sudo=args.sudo, dry_run=args.dry_run)
        die(str(e))

    print(f"wrote XML: {xml_path}")

    if not args.dry_run:
        rec = {
            "created_at": now_iso(),
            "updated_at": now_iso(),
            "profile": args.profile,
            "name": vm_name,
            "kind": "clone",
            "base_id": bid,
            "base_image": base_image,
            "image": str(image_path),
            "xml": str(xml_path),
            "defined": False,
            "started": False,
            "status": "disk-and-xml-created",
            "mac": clone_mac or "",
            "note": clone_note,
            "guest_customizations": customization_actions,
        }
        upsert_clone_record(state, rec)
        save_state(state)

    if args.define:
        run(["virsh", "define", str(xml_path)], sudo=args.sudo, dry_run=args.dry_run)
        if not args.dry_run:
            rec["defined"] = True
            rec["updated_at"] = now_iso()
            rec["status"] = "defined"
            upsert_clone_record(state, rec)
            save_state(state)

    if args.start:
        if not args.define:
            print("note: --start usually expects --define first")
        ensure_libvirt_network(
            args.network if args.network is not None else data.get("network"),
            sudo=args.sudo,
            dry_run=args.dry_run,
        )
        run(["virsh", "start", vm_name], sudo=args.sudo, dry_run=args.dry_run)
        if not args.dry_run:
            rec["started"] = True
            rec["updated_at"] = now_iso()
            rec["status"] = "started"
            upsert_clone_record(state, rec)
            save_state(state)

    print()
    print(f"clone: {vm_name}")
    print(f"base:  {bid}")
    print(f"image: {image_path}")
    print(f"xml:   {xml_path}")
    if clone_mac:
        print(f"mac:   {clone_mac}")
    if clone_note:
        print(f"note:  {first_note_line(clone_note, max_len=100)}")
    if customization_actions:
        print("guest customizations:")
        for action in customization_actions:
            print(f"  - {action}")


def cmd_guest_customize(args: argparse.Namespace) -> None:
    """Apply offline guest filesystem customizations to an existing clone."""
    ensure_dirs()
    data = load_profile(args.profile)
    state = load_state()

    matches = [
        c for c in state.get("clones", [])
        if c.get("profile") == args.profile and c.get("name") == args.clone
    ]
    if not matches:
        die(f"clone not found in vmfleet state: {args.profile}/{args.clone}")
    rec = matches[-1]

    image_path = Path(args.image).expanduser().resolve() if args.image else Path(rec.get("image", ""))
    if not image_path.exists():
        die(f"clone image does not exist: {image_path}")

    defined, dom_state = virsh_domain_info(args.clone, sudo=args.sudo)
    if defined and dom_state.lower() == "running" and not args.force:
        die(
            f"domain is running: {args.clone}\n"
            "Shut it down before offline guest customization, or use --force if you know it is safe."
        )

    mac = args.mac
    if not mac and defined:
        try:
            mac = first_mac_from_xml_text(capture(["virsh", "dumpxml", args.clone], sudo=args.sudo))
        except Exception:
            mac = None
    if not mac and rec.get("xml"):
        mac = first_mac_from_xml_file(rec["xml"])
    if args.sync_netplan_mac and not mac:
        die("could not determine clone MAC; pass --mac 52:54:00:xx:xx:xx")

    provisioning = resolve_provisioning_request(args)

    actions = apply_guest_customizations(
        image=image_path,
        mac_address=mac,
        sync_netplan_mac=args.sync_netplan_mac,
        netplan_file=args.netplan_file,
        netplan_iface=args.netplan_iface,
        netplan_dhcp6=args.dhcp6,
        netplan_optional=not args.netplan_required,
        sudoers_nopasswd=args.sudoers_nopasswd or [],
        reset_machine_id=args.reset_machine_id,
        hostname=args.hostname,
        enable_serial_console=args.enable_serial_console,
        write_files=args.write_file or [],
        write_texts=args.write_text or [],
        provisioning=provisioning,
        sudo=args.sudo,
        dry_run=args.dry_run,
    )

    if args.enable_serial_console:
        xml_actions = update_existing_domain_serial_console(
            domain_name=args.clone,
            recorded_xml=rec.get("xml"),
            sudo=args.sudo,
            dry_run=args.dry_run,
        )
        actions.extend(xml_actions)

    if not args.dry_run:
        rec["updated_at"] = now_iso()
        rec.setdefault("guest_customizations", [])
        rec["guest_customizations"].extend(actions)
        if mac:
            rec["mac"] = mac
        upsert_clone_record(state, rec)
        save_state(state)

    print(f"customized clone: {args.clone}")
    print(f"image:            {image_path}")
    if mac:
        print(f"mac:              {mac}")
    if actions:
        print("guest customizations:")
        for action in actions:
            print(f"  - {action}")
    else:
        print("guest customizations: none requested")


def cmd_record_clone(args: argparse.Namespace) -> None:
    """Manually add an already-created clone/domain to vmfleet state."""
    ensure_dirs()
    data = load_profile(args.profile)
    state = load_state()
    bid, base = current_base(data, args.base)

    vm_name = args.name
    image_path = Path(args.image).expanduser().resolve() if args.image else Path(data["image_dir"]) / f"{vm_name}.qcow2"
    xml_path = Path(args.xml).expanduser().resolve() if args.xml else Path(data["xml_dir"]) / f"{vm_name}.xml"

    if not image_path.exists() and not args.force:
        die(f"clone image does not exist: {image_path} (use --force to record anyway)")
    if not xml_path.exists() and not args.force:
        die(f"clone XML does not exist: {xml_path} (use --force to record anyway)")

    defined, dom_state = virsh_domain_info(vm_name, sudo=args.sudo)
    rec = {
        "created_at": now_iso(),
        "updated_at": now_iso(),
        "profile": args.profile,
        "name": vm_name,
        "kind": "clone",
        "base_id": bid,
        "base_image": base.get("image", ""),
        "image": str(image_path),
        "xml": str(xml_path),
        "defined": bool(defined),
        "started": dom_state.lower() == "running",
        "domain_state": dom_state,
        "status": "manually-recorded",
    }
    upsert_clone_record(state, rec, replace=args.replace)
    save_state(state)
    print(f"recorded clone: {vm_name}")
    print(f"profile:        {args.profile}")
    print(f"base:           {bid}")
    print(f"image:          {image_path}")
    print(f"xml:            {xml_path}")
    if defined:
        print(f"libvirt state:  {dom_state}")
    else:
        print("libvirt state:  not found by virsh")


def cmd_clones(args: argparse.Namespace) -> None:
    state = load_state()
    rows = [c for c in state.get("clones", []) if c.get("profile") == args.profile]

    if args.installers:
        rows = [c for c in rows if c.get("kind") == "iso-installer"]
    elif not args.all:
        # Normal `clones` output should show actual clones only.  ISO installer
        # records are bootstrap/history records; after finalize-init they may
        # point at the same base_id because the installer disk became the base.
        rows = [c for c in rows if c.get("kind", "clone") == "clone"]

    if args.base:
        rows = [c for c in rows if c.get("base_id") == args.base]

    if args.all or args.installers:
        print(f"{'CREATED':<25} {'KIND':<14} {'STATUS':<22} {'BASE':<24} {'NAME':<45} {'NOTE':<36} IMAGE")
        print("-" * 210)
        for c in rows:
            base = c.get("base_id") or c.get("base_id_for_template", "")
            print(
                f"{c.get('created_at', ''):<25} "
                f"{c.get('kind', 'clone'):<14} "
                f"{c.get('status', ''):<22} "
                f"{base:<24} "
                f"{c.get('name', ''):<45} "
                f"{first_note_line(str(c.get('note', '') or ''), max_len=34):<36} "
                f"{c.get('image', '')}"
            )
        return

    print(f"{'CREATED':<25} {'BASE':<24} {'NAME':<45} {'NOTE':<36} IMAGE")
    print("-" * 170)
    for c in rows:
        print(
            f"{c.get('created_at', ''):<25} "
            f"{c.get('base_id', ''):<24} "
            f"{c.get('name', ''):<45} "
            f"{first_note_line(str(c.get('note', '') or ''), max_len=34):<36} "
            f"{c.get('image', '')}"
        )

def path_key(path: str | Path) -> str:
    """Normalize a path for conservative same-file comparisons."""
    try:
        return str(Path(path).expanduser().resolve())
    except Exception:
        return str(Path(path).expanduser())


def undefine_domain(vm_name: str, *, sudo: bool, dry_run: bool) -> None:
    """Undefine a libvirt domain, trying robust UEFI/snapshot-safe forms first."""
    attempts = [
        ["virsh", "undefine", vm_name, "--nvram", "--managed-save", "--snapshots-metadata"],
        ["virsh", "undefine", vm_name, "--nvram"],
        ["virsh", "undefine", vm_name],
    ]
    last_error: Exception | None = None
    for i, cmd in enumerate(attempts):
        try:
            run(cmd, sudo=sudo, dry_run=dry_run)
            return
        except (subprocess.CalledProcessError, CommandFailed) as e:
            last_error = e
            if i < len(attempts) - 1:
                print("note: virsh undefine attempt failed; trying a simpler form", file=sys.stderr)
    if last_error is not None:
        raise last_error


def ensure_domain_absent(vm_name: str, *, sudo: bool, dry_run: bool, force: bool) -> None:
    """Refuse or replace a libvirt domain that would collide with iso-init/iso."""
    defined, state = virsh_domain_info(vm_name, sudo=sudo)
    if not defined:
        return
    if not force:
        die(
            f"libvirt domain already exists: {vm_name} (state: {state or 'unknown'})\n"
            "Use --force to destroy/undefine it and recreate, or pass --name for a new domain."
        )
    print(f"note: --force replacing existing domain {vm_name} ({state or 'unknown'})")
    if state.lower() in {"running", "paused", "in shutdown", "pmsuspended", "blocked"}:
        run(["virsh", "destroy", vm_name], sudo=sudo, dry_run=dry_run)
    undefine_domain(vm_name, sudo=sudo, dry_run=dry_run)


EFI_FALLBACK_PATH = "/boot/efi/EFI/BOOT/BOOTX64.EFI"
DEFAULT_EFI_LOADERS = [
    "/boot/efi/EFI/ubuntu/shimx64.efi",
    "/boot/efi/EFI/ubuntu/grubx64.efi",
    "/boot/efi/EFI/debian/shimx64.efi",
    "/boot/efi/EFI/debian/grubx64.efi",
    "/boot/efi/EFI/fedora/shimx64.efi",
    "/boot/efi/EFI/fedora/grubx64.efi",
]


def validate_guest_path(path: str) -> str:
    """Keep guestfish commands simple/safe by only allowing normal absolute paths."""
    if not path.startswith("/"):
        die(f"guest path must be absolute: {path}")
    if any(ch.isspace() for ch in path):
        die(f"guest path may not contain whitespace: {path}")
    if "'" in path or '"' in path or "\\" in path:
        die(f"guest path contains unsupported shell/guestfish metacharacters: {path}")
    return path


def guestfish_cmd(image: Path, *, readonly: bool) -> list[str]:
    cmd = ["guestfish"]
    if readonly:
        cmd.append("--ro")
    cmd += ["-a", str(image), "-i"]
    return cmd


def guestfish_run(image: Path, script: str, *, sudo: bool, dry_run: bool, readonly: bool = False, capture_output: bool = False) -> str:
    """Run a small guestfish script against a qcow/raw image."""
    full = sudo_prefix(sudo) + guestfish_cmd(image, readonly=readonly)
    print("$ " + " ".join(shell_quote(x) for x in full) + " <<'EOF'")
    print(script.rstrip())
    print("EOF")
    if dry_run:
        return ""
    if capture_output:
        return subprocess.check_output(full, input=script, text=True)
    subprocess.run(full, input=script, text=True, check=True)
    return ""


def guestfish_is_file(image: Path, guest_path: str, *, sudo: bool, dry_run: bool) -> bool:
    guest_path = validate_guest_path(guest_path)
    if dry_run:
        return False
    out = guestfish_run(
        image,
        f"is-file {guest_path}\n",
        sudo=sudo,
        dry_run=False,
        readonly=True,
        capture_output=True,
    )
    return any(line.strip().lower() == "true" for line in out.splitlines())


def find_efi_loader(image: Path, candidates: list[str], *, sudo: bool, dry_run: bool) -> str | None:
    for candidate in candidates:
        candidate = validate_guest_path(candidate)
        if dry_run:
            print(f"$ would check EFI loader candidate: {candidate}")
            continue
        try:
            if guestfish_is_file(image, candidate, sudo=sudo, dry_run=False):
                return candidate
        except subprocess.CalledProcessError as e:
            die(
                "guestfish failed while inspecting the disk. Make sure the VM is shut down and libguestfs-tools is installed.\n"
                f"image: {image}\n"
                f"error: {e}"
            )
    return None


def backup_disk_image(image: Path, *, sudo: bool, dry_run: bool) -> Path:
    ts = datetime.now(timezone.utc).astimezone().strftime("%Y%m%d-%H%M%S")
    backup = image.with_name(f"{image.name}.bak-{ts}")
    run(
        ["cp", "--reflink=auto", "--sparse=always", "--preserve=mode,timestamps", str(image), str(backup)],
        sudo=sudo,
        dry_run=dry_run,
    )
    return backup


def cmd_fix_uefi(args: argparse.Namespace) -> None:
    """Install a portable UEFI fallback bootloader into a clone/base disk."""
    ensure_dirs()
    require_tool("guestfish")

    data = load_profile(args.profile)
    state = load_state()

    target_kind = "image"
    target_name = ""
    image_path: Path
    vm_name: str | None = None
    base_id: str | None = None

    if args.clone:
        target_kind = "clone"
        target_name = args.clone
        matches = [
            c for c in state.get("clones", [])
            if c.get("profile") == args.profile and c.get("name") == args.clone
        ]
        if not matches:
            die(f"clone record not found for profile/name: {args.profile}/{args.clone}")
        rec = matches[-1]
        if rec.get("kind", "clone") != "clone" and not args.include_installers:
            die(f"record {args.clone!r} is kind={rec.get('kind')!r}; use --include-installers if intended")
        image_path = Path(rec.get("image", "")).expanduser().resolve()
        vm_name = args.clone
        base_id = rec.get("base_id")
    elif args.base:
        target_kind = "base"
        base_id, base = current_base(data, args.base)
        target_name = base_id
        image_path = Path(base.get("image", "")).expanduser().resolve()
    else:
        target_kind = "image"
        target_name = str(args.image)
        image_path = Path(args.image).expanduser().resolve()

    if not image_path.exists():
        die(f"target image does not exist: {image_path}")

    # Avoid editing an active domain's disk. For base images, there may not be a
    # domain to check; for clones, the name is the domain name.
    if vm_name:
        defined, dom_state = virsh_domain_info(vm_name, sudo=args.sudo)
        if defined and dom_state.lower() == "running" and not args.force:
            die(
                "refusing to edit the disk of a running VM:\n"
                f"  domain: {vm_name}\n"
                f"  state:  {dom_state}\n\n"
                f"Shut it down first, or re-run with --force if you really know it is safe."
            )

    if target_kind == "base":
        # This is allowed, but it is intentionally loud because existing clones
        # may already depend on this backing image.
        dependent = [
            c.get("name") for c in state.get("clones", [])
            if c.get("profile") == args.profile and c.get("base_id") == base_id and c.get("kind", "clone") == "clone"
        ]
        if dependent and not args.force:
            die(
                "refusing to modify a base image that already has recorded clones:\n"
                f"  profile: {args.profile}\n"
                f"  base:    {base_id}\n"
                f"  clones:  {', '.join(str(x) for x in dependent)}\n\n"
                "For confirming the UEFI issue, run fix-uefi on the broken clone first.\n"
                "Use --force only if you intentionally want to repair the base backing image."
            )

    candidates = [validate_guest_path(x) for x in (args.loader or DEFAULT_EFI_LOADERS)]
    fallback = validate_guest_path(args.fallback)

    print("fix-uefi target:")
    print(f"  profile: {args.profile}")
    print(f"  kind:    {target_kind}")
    print(f"  name:    {target_name}")
    if base_id:
        print(f"  base:    {base_id}")
    print(f"  image:   {image_path}")
    print(f"  target:  {fallback}")
    print()

    fallback_exists = False
    if not args.dry_run:
        try:
            fallback_exists = guestfish_is_file(image_path, fallback, sudo=args.sudo, dry_run=False)
        except subprocess.CalledProcessError as e:
            die(
                "guestfish failed while checking the fallback EFI path. Make sure the VM is shut down and libguestfs-tools is installed.\n"
                f"image: {image_path}\n"
                f"error: {e}"
            )
    else:
        print(f"$ would check whether fallback already exists: {fallback}")

    if fallback_exists and not args.overwrite:
        print(f"fallback EFI loader already exists: {fallback}")
        print("Nothing changed. If the VM still does not boot, the problem is probably not the missing fallback loader.")
        return

    loader = args.loader[0] if args.loader and len(args.loader) == 1 else None
    if loader and not args.dry_run:
        if not guestfish_is_file(image_path, loader, sudo=args.sudo, dry_run=False):
            die(f"requested loader does not exist inside guest image: {loader}")
    elif not loader:
        loader = find_efi_loader(image_path, candidates, sudo=args.sudo, dry_run=args.dry_run)

    if args.dry_run:
        print("$ would copy the first existing loader candidate to the fallback path")
        return

    if not loader:
        die(
            "could not find a known EFI loader inside the guest image. Checked:\n"
            + "\n".join(f"  {x}" for x in candidates)
            + "\n\nYou can specify one explicitly with --loader /boot/efi/EFI/<vendor>/<file>.efi"
        )

    if not args.yes:
        die("refusing to modify disk without --yes; use --dry-run to preview", code=2)

    backup = None
    if not args.no_backup:
        backup = backup_disk_image(image_path, sudo=args.sudo, dry_run=args.dry_run)

    script_lines = [
        "mkdir-p /boot/efi/EFI/BOOT",
    ]
    if fallback_exists:
        script_lines.append(f"rm {fallback}")
    script_lines.append(f"copy-file {loader} {fallback}")
    guestfish_run(image_path, "\n".join(script_lines) + "\n", sudo=args.sudo, dry_run=args.dry_run, readonly=False)

    print()
    print("UEFI fallback bootloader installed.")
    print(f"  copied: {loader}")
    print(f"  to:     {fallback}")
    if backup:
        print(f"  backup: {backup}")
    print()
    print("Now try booting the VM again. If it boots, this confirmed the missing fallback EFI path was the issue.")


def cmd_delete_clone(args: argparse.Namespace) -> None:
    """Delete a recorded clone safely: undefine domain, remove files, remove state."""
    ensure_dirs()
    require_tool("virsh")

    if not args.yes and not args.dry_run:
        die("refusing to delete without --yes; use --dry-run to preview", code=2)

    data = load_profile(args.profile)
    state = load_state()

    matches = [
        c for c in state.get("clones", [])
        if c.get("profile") == args.profile and c.get("name") == args.name
    ]
    if not matches:
        if not args.force:
            die(f"clone record not found for profile/name: {args.profile}/{args.name}")
        rec = {
            "profile": args.profile,
            "name": args.name,
            "kind": "clone",
            "image": str(Path(data["image_dir"]) / f"{args.name}.qcow2"),
            "xml": str(Path(data["xml_dir"]) / f"{args.name}.xml"),
        }
    else:
        rec = matches[-1]

    kind = rec.get("kind", "clone")
    if kind != "clone" and not args.include_installers:
        die(
            f"record {args.name!r} is kind={kind!r}, not a normal clone.\n"
            "Use --include-installers if you intentionally want to delete an installer/bootstrap VM."
        )

    image_path = Path(args.image).expanduser().resolve() if args.image else Path(rec.get("image") or Path(data["image_dir"]) / f"{args.name}.qcow2")
    xml_path = Path(args.xml).expanduser().resolve() if args.xml else Path(rec.get("xml") or Path(data["xml_dir"]) / f"{args.name}.xml")

    # Never delete a disk that is registered as a base image for this profile.
    target_image_key = path_key(image_path)
    for bid, base in data.get("bases", {}).items():
        base_image = base.get("image")
        if base_image and path_key(base_image) == target_image_key:
            die(
                "refusing to delete clone because its image is registered as a base:\n"
                f"  profile: {args.profile}\n"
                f"  base:    {bid}\n"
                f"  image:   {image_path}\n\n"
                "Use bases/promote/add-base workflows for base lifecycle changes."
            )

    print("delete-clone plan:")
    print(f"  profile: {args.profile}")
    print(f"  name:    {args.name}")
    print(f"  kind:    {kind}")
    print(f"  image:   {image_path}")
    print(f"  xml:     {xml_path}")
    print()

    defined, dom_state = virsh_domain_info(args.name, sudo=args.sudo)
    if defined:
        state_l = dom_state.lower()
        running_states = {"running", "paused", "in shutdown", "pmsuspended", "blocked"}
        if any(s in state_l for s in running_states):
            if args.destroy:
                run(["virsh", "destroy", args.name], sudo=args.sudo, dry_run=args.dry_run)
            else:
                die(
                    f"domain is not shut off; current state: {dom_state!r}\n"
                    "Shut it down first, or re-run with --destroy to power it off immediately."
                )
        if not args.keep_domain:
            undefine_domain(args.name, sudo=args.sudo, dry_run=args.dry_run)
    else:
        print("note: domain is not defined in libvirt, continuing with file/state cleanup")

    if not args.keep_disk:
        if image_path.exists() or args.force:
            remove_file(image_path, sudo=args.sudo, dry_run=args.dry_run)
        else:
            print(f"note: clone disk does not exist, skipping: {image_path}")

    if not args.keep_xml:
        if xml_path.exists() or args.force:
            remove_file(xml_path, sudo=args.sudo, dry_run=args.dry_run)
        else:
            print(f"note: XML file does not exist, skipping: {xml_path}")

    if not args.keep_state and not args.dry_run:
        before = len(state.get("clones", []))
        state["clones"] = [
            c for c in state.get("clones", [])
            if not (c.get("profile") == args.profile and c.get("name") == args.name)
        ]
        after = len(state.get("clones", []))
        save_state(state)
        print(f"removed state records: {before - after}")

    print("delete-clone complete")



def is_under_path(path: str | Path, root: str | Path) -> bool:
    try:
        Path(path).expanduser().resolve().relative_to(Path(root).expanduser().resolve())
        return True
    except Exception:
        return False


def cmd_delete_base(args: argparse.Namespace) -> None:
    """Delete a base generation safely from a profile."""
    ensure_dirs()

    if not args.yes and not args.dry_run:
        die("refusing to delete base without --yes; use --dry-run to preview", code=2)

    data = load_profile(args.profile)
    state = load_state()
    bases = data.get("bases", {}) or {}

    if args.base not in bases:
        die(f"base id not found in profile {args.profile!r}: {args.base}")

    base = bases[args.base]
    current = data.get("current_base")

    if args.new_current and args.new_current not in bases:
        die(f"--new-current base id not found in profile: {args.new_current}")
    if args.new_current == args.base:
        die("--new-current cannot be the base being deleted")

    if current == args.base and not args.force_current:
        msg = (
            f"refusing to delete current base {args.base!r}.\n"
            "First promote or select another base, or re-run with --force-current"
        )
        if len(bases) > 1:
            msg += " and --new-current OTHER_BASE"
        die(msg)

    dependents = [
        c for c in state.get("clones", [])
        if c.get("profile") == args.profile
        and c.get("kind", "clone") == "clone"
        and c.get("base_id") == args.base
    ]
    if dependents and not args.force:
        print("dependent clones still reference this base:")
        for c in dependents:
            print(f"  - {c.get('name')} -> {c.get('image')}")
        die(
            f"refusing to delete base {args.base!r} because {len(dependents)} clone(s) still depend on it.\n"
            "Delete those clones first, or re-run with --force if you intentionally want stale/broken dependent clones."
        )

    image_path = Path(base.get("image", "")).expanduser()
    template_path = Path(base.get("template_xml", "")).expanduser() if base.get("template_xml") else None

    print("delete-base plan:")
    print(f"  profile:       {args.profile}")
    print(f"  base:          {args.base}")
    print(f"  current_base:  {current}")
    print(f"  image:         {image_path}")
    print(f"  template_xml:  {template_path or ''}")
    print(f"  dependents:    {len(dependents)}")
    if current == args.base:
        new_current = args.new_current or ""
        if not new_current:
            remaining = [bid for bid in bases if bid != args.base]
            new_current = remaining[-1] if remaining else ""
        print(f"  new_current:   {new_current or 'None'}")
    print()

    if args.dry_run:
        return

    if not args.keep_image:
        if image_path and image_path.exists():
            remove_file(image_path, sudo=args.sudo, dry_run=False)
        else:
            print(f"note: base image does not exist, skipping: {image_path}")

    if not args.keep_template and template_path:
        # Stored templates normally live under ~/.config/vmfleet/templates.
        # Avoid deleting arbitrary user-supplied XML paths unless --force is set.
        template_key = path_key(template_path)
        shared_by = [
            bid for bid, other in bases.items()
            if bid != args.base
            and other.get("template_xml")
            and path_key(other.get("template_xml")) == template_key
        ]
        if shared_by:
            print(
                "note: not deleting template XML because other base(s) still reference it: "
                + ", ".join(shared_by)
            )
        elif template_path.exists():
            if is_under_path(template_path, TEMPLATES_DIR) or args.force:
                remove_file(template_path, sudo=False, dry_run=False)
            else:
                print(f"note: template XML is outside vmfleet template store, not deleting without --force: {template_path}")
        else:
            print(f"note: template XML does not exist, skipping: {template_path}")

    if not args.keep_profile_entry:
        del data["bases"][args.base]

        if data.get("current_base") == args.base:
            if args.new_current:
                data["current_base"] = args.new_current
            else:
                remaining = list(data.get("bases", {}).keys())
                data["current_base"] = remaining[-1] if remaining else None

        save_profile(args.profile, data)
        print(f"removed base record: {args.base}")
        print(f"current_base is now: {data.get('current_base')}")

    print("delete-base complete")



def strip_editor_comments(text: str) -> str:
    """Return commit-message-style content with comment lines removed."""
    lines = []
    for line in text.splitlines():
        if line.lstrip().startswith("#"):
            continue
        lines.append(line.rstrip())
    # Trim leading/trailing blank lines while preserving intentional paragraphs.
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    return "\n".join(lines)


def read_note_file(path: str | Path) -> str:
    p = Path(path).expanduser()
    if not p.exists():
        die(f"note file does not exist: {p}")
    if not p.is_file():
        die(f"note file is not a regular file: {p}")
    return p.read_text(encoding="utf-8")


def edit_note_in_editor(*, initial_note: str, profile: str, clone: str, base_id: str, previous_base: str | None) -> str:
    """Open $VISUAL/$EDITOR for a promote note, like a git commit message."""
    editor = os.environ.get("VISUAL") or os.environ.get("EDITOR") or "vi"
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix="vmfleet-promote-note-", suffix=".txt", dir=str(STATE_DIR))
    path = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            if initial_note.strip():
                f.write(initial_note.rstrip() + "\n\n")
            f.write("# vmfleet promote note\n")
            f.write(f"# profile:       {profile}\n")
            f.write(f"# clone:         {clone}\n")
            f.write(f"# new base id:   {base_id}\n")
            if previous_base:
                f.write(f"# previous base: {previous_base}\n")
            f.write("#\n")
            f.write("# Lines starting with # are ignored. Leave empty for no note.\n")

        # Use the shell so EDITOR='vim -f' or EDITOR='code --wait' works.
        subprocess.run(f"{editor} {shell_quote(str(path))}", shell=True, check=True)
        return strip_editor_comments(path.read_text(encoding="utf-8"))
    except subprocess.CalledProcessError as e:
        die(f"editor exited unsuccessfully: {editor} ({e})")
    finally:
        try:
            path.unlink()
        except FileNotFoundError:
            pass


def edit_clone_note_in_editor(*, initial_note: str, profile: str, vm_name: str, base_id: str) -> str:
    """Open $VISUAL/$EDITOR for a clone note, like a git commit message."""
    editor = os.environ.get("VISUAL") or os.environ.get("EDITOR") or "vi"
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix="vmfleet-clone-note-", suffix=".txt", dir=str(STATE_DIR))
    path = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            if initial_note.strip():
                f.write(initial_note.rstrip() + "\n\n")
            f.write("# vmfleet clone note\n")
            f.write(f"# profile: {profile}\n")
            f.write(f"# clone:   {vm_name}\n")
            if base_id:
                f.write(f"# base:    {base_id}\n")
            f.write("#\n")
            f.write("# Lines starting with # are ignored. Leave empty for no note.\n")

        subprocess.run(f"{editor} {shell_quote(str(path))}", shell=True, check=True)
        return strip_editor_comments(path.read_text(encoding="utf-8"))
    except subprocess.CalledProcessError as e:
        die(f"editor exited unsuccessfully: {editor} ({e})")
    finally:
        try:
            path.unlink()
        except FileNotFoundError:
            pass


def collect_clone_note(args: argparse.Namespace, *, vm_name: str, base_id: str) -> str:
    note_parts: list[str] = []
    if getattr(args, "note_file", None):
        note_parts.append(strip_editor_comments(read_note_file(args.note_file)))
    if getattr(args, "note", None):
        note_parts.append(str(args.note).strip())
    note = "\n\n".join(part for part in note_parts if part.strip())

    if getattr(args, "edit_note", False):
        if getattr(args, "dry_run", False):
            print("$ open editor for clone note")
            return note
        note = edit_clone_note_in_editor(
            initial_note=note,
            profile=args.profile,
            vm_name=vm_name,
            base_id=base_id,
        )
    return note


def collect_promote_note(args: argparse.Namespace, *, clone: dict[str, Any]) -> str:
    note_parts: list[str] = []
    if getattr(args, "note_file", None):
        note_parts.append(strip_editor_comments(read_note_file(args.note_file)))
    if getattr(args, "note", None):
        note_parts.append(str(args.note).strip())
    note = "\n\n".join(part for part in note_parts if part.strip())

    if getattr(args, "edit_note", False):
        if getattr(args, "dry_run", False):
            print("$ open editor for promote note")
            return note
        note = edit_note_in_editor(
            initial_note=note,
            profile=args.profile,
            clone=args.clone,
            base_id=args.id,
            previous_base=clone.get("base_id"),
        )
    return note


def first_note_line(note: str, *, max_len: int = 72) -> str:
    for line in str(note or "").splitlines():
        line = line.strip()
        if line:
            if len(line) > max_len:
                return line[: max_len - 1] + "…"
            return line
    return ""


def cmd_note_clone(args: argparse.Namespace) -> None:
    """Set, edit, or clear a human-readable note on a clone record."""
    ensure_dirs()
    state = load_state()
    matches = [
        c for c in state.get("clones", [])
        if c.get("profile") == args.profile and c.get("name") == args.name
    ]
    if not matches:
        die(f"clone record not found for profile/name: {args.profile}/{args.name}")

    rec = matches[-1]
    if args.clear:
        note = ""
    else:
        note = collect_clone_note(args, vm_name=args.name, base_id=rec.get("base_id") or rec.get("base_id_for_template") or "")
        if not note and not args.edit_note:
            die("provide --note, --note-file, --edit-note, or --clear")

    rec["note"] = note
    rec["updated_at"] = now_iso()
    upsert_clone_record(state, rec)
    save_state(state)

    print(f"clone: {args.name}")
    if note:
        print(f"note:  {first_note_line(note, max_len=100)}")
    else:
        print("note:  cleared")


def cmd_history(args: argparse.Namespace) -> None:
    data = load_profile(args.profile)
    bases = data.get("bases", {}) or {}
    current = data.get("current_base")

    rows = []
    for bid, base in bases.items():
        rows.append((str(base.get("created_at", "")), bid, base))
    rows.sort(key=lambda item: item[0])
    if getattr(args, "reverse", False):
        rows.reverse()

    print(f"profile: {args.profile}")
    print(f"current_base: {current}")
    print()

    if getattr(args, "verbose", False):
        for created, bid, base in rows:
            marker = "*" if bid == current else " "
            print(f"{marker} {bid}")
            print(f"  created:       {created}")
            if base.get("previous_base"):
                print(f"  previous base: {base.get('previous_base')}")
            if base.get("promoted_from_clone"):
                print(f"  from clone:    {base.get('promoted_from_clone')}")
            if base.get("image"):
                print(f"  image:         {base.get('image')}")
            note = str(base.get("note", "") or "").rstrip()
            if note:
                print("  note:")
                for line in note.splitlines():
                    print(f"    {line}")
            else:
                print("  note:          ")
            print()
        return

    print(f"{'CUR':<3} {'CREATED':<25} {'BASE ID':<28} {'PREVIOUS':<24} {'FROM CLONE':<32} NOTE")
    print("-" * 150)
    for created, bid, base in rows:
        marker = "*" if bid == current else ""
        print(
            f"{marker:<3} "
            f"{created:<25} "
            f"{bid:<28} "
            f"{str(base.get('previous_base', '') or ''):<24} "
            f"{str(base.get('promoted_from_clone', '') or ''):<32} "
            f"{first_note_line(str(base.get('note', '') or ''))}"
        )


def cmd_promote(args: argparse.Namespace) -> None:
    ensure_dirs()
    require_tool("qemu-img")

    data = load_profile(args.profile)
    state = load_state()

    matches = [
        c for c in state.get("clones", [])
        if c.get("profile") == args.profile and c.get("name") == args.clone
    ]
    if not matches:
        die(f"clone not found in state for profile {args.profile}: {args.clone}")
    clone = matches[-1]
    promote_note = collect_promote_note(args, clone=clone)

    out = Path(args.output) if args.output else Path(data["image_dir"]) / f"{data['name_prefix']}-base-{args.id}.qcow2"
    if out.exists() and not args.force:
        die(f"output base already exists: {out} (use --force to overwrite)")

    if not args.yes:
        print("This will FLATTEN the clone disk into a new standalone base image.")
        print("Make sure the VM is shut down and cleaned up first.")
        die("re-run with --yes when ready", code=2)

    run(["qemu-img", "convert", "-O", "qcow2", clone["image"], str(out)], sudo=args.sudo, dry_run=args.dry_run)

    read_only = bool(getattr(args, "chmod_readonly_base", False) or args.immutable_base)
    if read_only:
        protect_base_image(out, sudo=args.sudo, dry_run=args.dry_run, immutable=args.immutable_base)

    old_base = data["bases"].get(clone["base_id"], {})
    source_template_xml = (
        old_base.get("template_xml")
        or data["bases"].get(data.get("current_base"), {}).get("template_xml")
        or clone.get("xml")
    )
    if not source_template_xml or not Path(source_template_xml).expanduser().exists():
        if clone.get("xml") and Path(clone["xml"]).expanduser().exists():
            source_template_xml = clone["xml"]
        else:
            die(
                "could not find a template XML to snapshot for the new promoted base:\n"
                f"  previous base: {clone.get('base_id')}\n"
                f"  previous template: {source_template_xml}\n"
                f"  clone xml: {clone.get('xml')}\n\n"
                "Fix the previous/current base with set-template, or pass a valid clone XML by repairing the vmfleet state."
            )

    if args.dry_run:
        stored_template_xml = str(source_template_xml)
    else:
        stored_template_xml = store_template_xml(
            profile=args.profile,
            base_id=args.id,
            template_xml=source_template_xml,
            sudo=args.sudo,
        )

    data.setdefault("bases", {})[args.id] = {
        "id": args.id,
        "image": abspath(out),
        "template_xml": stored_template_xml,
        "source_template_xml": abspath(source_template_xml),
        "created_at": now_iso(),
        "promoted_from_clone": args.clone,
        "previous_base": clone["base_id"],
        "note": promote_note,
        "read_only": read_only,
        "immutable": bool(args.immutable_base),
    }
    if read_only:
        data["bases"][args.id]["locked_at"] = now_iso()

    data.setdefault("history", []).append({
        "created_at": now_iso(),
        "action": "promote",
        "profile": args.profile,
        "from_clone": args.clone,
        "previous_base": clone.get("base_id"),
        "new_base": args.id,
        "image": abspath(out),
        "note": promote_note,
    })

    if args.make_current:
        data["current_base"] = args.id

    if not args.dry_run:
        save_profile(args.profile, data)

    print(f"new base: {args.id} -> {out}")
    if read_only:
        print(f"base locked read-only: {out}")
    if args.make_current:
        print(f"current base is now: {args.id}")
    if promote_note:
        print(f"note: {first_note_line(promote_note, max_len=100)}")


def cmd_lock_base(args: argparse.Namespace) -> None:
    ensure_dirs()
    data = load_profile(args.profile)

    if args.all:
        targets = sorted(data.get("bases", {}).items())
    else:
        bid, base = current_base(data, args.base)
        targets = [(bid, base)]

    if not targets:
        die("no bases found")

    for bid, base in targets:
        image = base.get("image")
        if not image:
            die(f"base {bid!r} has no image path")
        protect_base_image(image, sudo=args.sudo, dry_run=args.dry_run, immutable=args.immutable_base)
        mark_base_protected(base, read_only=True, immutable=args.immutable_base or bool(base.get("immutable")))
        print(f"locked base {bid}: {image}")

    data["base_readonly"] = True
    data["enforce_filesystem_readonly"] = True
    if not args.dry_run:
        save_profile(args.profile, data)


def cmd_unlock_base(args: argparse.Namespace) -> None:
    ensure_dirs()
    data = load_profile(args.profile)

    if args.all:
        targets = sorted(data.get("bases", {}).items())
    else:
        bid, base = current_base(data, args.base)
        targets = [(bid, base)]

    if not targets:
        die("no bases found")

    if not args.yes:
        print("This will make selected base image files writable again and disable filesystem read-only enforcement for the profile.")
        print("The vmfleet base/clone bookkeeping still protects you from deleting bases accidentally.")
        die("re-run with --yes if you want to unlock", code=2)

    for bid, base in targets:
        image = base.get("image")
        if not image:
            die(f"base {bid!r} has no image path")
        immutable = args.immutable_base or bool(base.get("immutable"))
        unprotect_base_image(image, sudo=args.sudo, dry_run=args.dry_run, immutable=immutable)
        mark_base_protected(base, read_only=False, immutable=False)
        print(f"unlocked base {bid}: {image}")

    data["base_readonly"] = False
    data["enforce_filesystem_readonly"] = False
    if not args.dry_run:
        save_profile(args.profile, data)



def cmd_set_template(args: argparse.Namespace) -> None:
    ensure_dirs()
    data = load_profile(args.profile)

    if args.all:
        targets = sorted(data.get("bases", {}).items())
    else:
        bid, base = current_base(data, args.base)
        targets = [(bid, base)]

    if not targets:
        die("no bases found")

    for bid, base in targets:
        stored = store_template_xml(
            profile=args.profile,
            base_id=bid,
            template_xml=args.template_xml,
            sudo=args.sudo,
        )
        base["template_xml"] = stored
        base["source_template_xml"] = abspath(args.template_xml)
        base["template_updated_at"] = now_iso()
        print(f"template for base {bid}: {stored}")

    save_profile(args.profile, data)


def cmd_doctor(args: argparse.Namespace) -> None:
    data = load_profile(args.profile)
    ok = True
    print(f"profile: {args.profile}")
    print(f"profile file: {profile_file(args.profile)}")
    print()
    for bid, base in sorted(data.get("bases", {}).items()):
        image = base.get("image")
        template = base.get("template_xml")
        print(f"base: {bid}")
        for label, path in (("image", image), ("template", template)):
            if label == "image" and not path and base.get("kind") == "hardware-template":
                print(f"  {label:<8} {'n/a':<8} hardware-template (no disk)")
                continue
            exists = bool(path and Path(path).exists())
            print(f"  {label:<8} {'OK' if exists else 'MISSING':<8} {path}")
            ok = ok and exists
        if image and Path(image).exists():
            print(f"  readonly {'yes' if is_readonly_file(image) else 'no'} mode={mode_string(image)}")
        print()
    if not ok:
        die("profile has missing files; fix with set-template/add-base or edit the profile", code=2)



def cmd_reset_profile(args: argparse.Namespace) -> None:
    """Remove vmfleet's config/state for one profile only.

    This intentionally does NOT delete qcow2 images, libvirt XML files, or
    libvirt domains. It only removes vmfleet's bookkeeping so you can start
    clean without risking VM data.
    """
    pf = profile_file(args.profile)
    tmpl_dir = TEMPLATES_DIR / args.profile

    state = load_state()
    old_clones = state.get("clones", [])
    new_clones = [c for c in old_clones if c.get("profile") != args.profile]
    had_profile_state = args.profile in state.get("profiles", {})

    if not args.yes:
        print("This will remove vmfleet bookkeeping only:")
        print(f"  profile file:  {pf}")
        print(f"  template dir:   {tmpl_dir}")
        print(f"  state entries:  {len(old_clones) - len(new_clones)} clone record(s)")
        print()
        print("It will NOT delete qcow2 images, libvirt XML, or libvirt domains.")
        die("re-run with --yes when ready", code=2)

    if pf.exists():
        pf.unlink()
        print(f"removed profile: {pf}")
    else:
        print(f"profile already absent: {pf}")

    if tmpl_dir.exists():
        shutil.rmtree(tmpl_dir)
        print(f"removed template dir: {tmpl_dir}")
    else:
        print(f"template dir already absent: {tmpl_dir}")

    if "profiles" in state and args.profile in state["profiles"]:
        del state["profiles"][args.profile]
    state["clones"] = new_clones
    if had_profile_state or len(old_clones) != len(new_clones):
        save_state(state)
        print(f"cleaned state file: {STATE_FILE}")
    else:
        print("no matching state entries")

def cmd_show(args: argparse.Namespace) -> None:
    data = load_profile(args.profile)
    print(json.dumps(data, indent=2, sort_keys=True))


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Manage libvirt qcow2 clones from tracked base images.")
    p.add_argument("--version", action="version", version=f"vmfleet {VERSION}")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("profiles", aliases=["list-profiles", "ls-profiles"], help="list all vmfleet profiles")
    s.add_argument("--json", action="store_true", help="print machine-readable JSON")
    s.set_defaults(func=cmd_profiles)

    s = sub.add_parser("init", help="create a VM family profile")
    s.add_argument("profile")
    s.add_argument("--base-id")
    s.add_argument("--base-image", required=True)
    s.add_argument("--template-xml", required=True)
    s.add_argument("--name-prefix", required=True)
    s.add_argument("--image-dir", default="/var/lib/libvirt/images")
    s.add_argument("--xml-dir", default="/etc/libvirt/qemu")
    s.add_argument("--memory-mib", type=int, help=f"profile memory in MiB; default {DEFAULT_MEMORY_MIB} (16 GiB)")
    s.add_argument("--vcpus", type=int, required=True)
    s.add_argument("--network", default="default")
    s.add_argument("--note")
    s.add_argument("--sudo", action="store_true", help="use sudo for chmod/chattr operations")
    s.add_argument("--no-readonly-base", action="store_true", help="deprecated/no-op; bases are not chmod read-only by default")
    s.add_argument("--chmod-readonly-base", action="store_true", help="opt in: chmod the initial base read-only; not recommended if QEMU needs write locks")
    s.add_argument("--immutable-base", action="store_true", help="also run chattr +i on the base image")
    s.add_argument("--force", action="store_true")
    s.set_defaults(func=cmd_init)

    s = sub.add_parser("add-base", help="register a new base image generation")
    s.add_argument("profile")
    s.add_argument("--id", required=True)
    s.add_argument("--image", required=True)
    s.add_argument("--template-xml")
    s.add_argument("--make-current", action="store_true")
    s.add_argument("--note")
    s.add_argument("--sudo", action="store_true", help="use sudo for chmod/chattr operations")
    s.add_argument("--no-readonly-base", action="store_true", help="deprecated/no-op; bases are not chmod read-only by default")
    s.add_argument("--chmod-readonly-base", action="store_true", help="opt in: chmod this base read-only; not recommended if QEMU needs write locks")
    s.add_argument("--immutable-base", action="store_true", help="also run chattr +i on the base image")
    s.add_argument("--force", action="store_true")
    s.set_defaults(func=cmd_add_base)

    s = sub.add_parser("set-current", aliases=["use-base", "checkout-base"], help="set the default/current base for future clones")
    s.add_argument("profile")
    s.add_argument("--base", required=True, help="base id to make current")
    s.add_argument("--note", help="optional reason for switching current base")
    s.set_defaults(func=cmd_set_current)

    s = sub.add_parser("bases", help="list base generations for a profile")
    s.add_argument("profile")
    s.set_defaults(func=cmd_bases)

    s = sub.add_parser("lock-base", help="opt in: chmod base image(s) read-only and enforce read-only policy")
    s.add_argument("profile")
    s.add_argument("--base", help="base id; default is profile current_base")
    s.add_argument("--all", action="store_true", help="lock all bases in this profile")
    s.add_argument("--sudo", action="store_true")
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("--immutable-base", action="store_true", help="also run chattr +i")
    s.set_defaults(func=cmd_lock_base)

    s = sub.add_parser("unlock-base", help="emergency: make a base image writable again")
    s.add_argument("profile")
    s.add_argument("--base", help="base id; default is profile current_base")
    s.add_argument("--all", action="store_true", help="unlock all bases in this profile")
    s.add_argument("--sudo", action="store_true")
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("--immutable-base", action="store_true", help="also run chattr -i before chmod")
    s.add_argument("--yes", action="store_true")
    s.set_defaults(func=cmd_unlock_base)

    s = sub.add_parser("clone", help="create a clone from the current or selected base")
    s.add_argument("profile")
    s.add_argument("--base", help="base id; default is profile current_base")
    s.add_argument("--name", help="explicit VM/domain name")
    s.add_argument("--memory-mib", type=int, help=f"override memory; default {DEFAULT_MEMORY_MIB} MiB (16 GiB), or the profile value if that is larger")
    s.add_argument("--vcpus", type=int)
    s.add_argument("--network", help="override network name")
    s.add_argument("--define", action="store_true")
    s.add_argument("--start", action="store_true")
    s.add_argument("--sudo", action="store_true")
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("--force", action="store_true")
    s.add_argument("--keep", action="store_true", help="keep partial image/xml files if setup fails")
    s.add_argument("--note", help="one-line or quoted multi-line clone note shown by `clones`")
    s.add_argument("--note-file", help="read clone note from a file; # comment lines are ignored")
    s.add_argument("--edit-note", action="store_true", help="open $VISUAL/$EDITOR for a commit-message-style clone note")
    s.add_argument("--lock-base", action="store_true", help="opt in: chmod the selected base read-only before cloning")
    s.add_argument("--sync-netplan-mac", action="store_true", help="offline-edit guest netplan to match the clone's generated MAC before first boot")
    s.add_argument("--netplan-file", default="/etc/netplan/00-installer-config.yaml", help="guest netplan file to write when using --sync-netplan-mac")
    s.add_argument("--netplan-iface", default="enp1s0", help="guest interface name to put in the netplan file; default enp1s0")
    s.add_argument("--dhcp6", action="store_true", help="write dhcp6: true in generated netplan; default is false to avoid network-online boot waits")
    s.add_argument("--netplan-required", action="store_true", help="write optional: false in generated netplan; default optional:true avoids boot hangs")
    s.add_argument("--sudoers-nopasswd", action="append", metavar="USER", help="offline-create /etc/sudoers.d/USER with USER ALL=(ALL) NOPASSWD:ALL; may be repeated")
    s.add_argument("--reset-machine-id", action="store_true", help="offline-reset /etc/machine-id and D-Bus machine-id so clones get unique DHCP/client identity")
    s.add_argument("--hostname", help="set guest OS hostname by writing /etc/hostname and updating /etc/hosts")
    s.add_argument("--enable-serial-console", action="store_true", help="enable virsh console via libvirt ttyS0 serial/console devices and serial-getty@ttyS0")
    s.add_argument("--write-file", action="append", metavar="GUEST_PATH=HOST_FILE", help="generic offline guest upload; may be repeated")
    s.add_argument("--write-text", action="append", metavar="GUEST_PATH=TEXT", help="generic offline guest text write; may be repeated")
    s.add_argument("--provision", metavar="INI", help="INI provisioning recipe used by --install-* and --make-default-shell-zsh")
    s.add_argument("--guest-user", help="override [guest] user from the provisioning recipe")
    s.add_argument("--install-packages", action="store_true", help="install [packages] items from --provision before first boot")
    s.add_argument("--install-configs", action="store_true", help="install [configs] host-to-guest files from --provision")
    s.add_argument("--install-extras", action="store_true", help="run [extras], copy [plugins], [extra-configs], and [extra-dirs] from --provision; review the recipe first")
    s.add_argument("--openclaw-extras", action="store_true", help="OpenClaw guest setup: zsh completion, nvm+Node 26, npm openclaw@latest, ~/.config/openclaw, and copy host GitHub token if present")
    s.add_argument("--openclaw-github-token-file", metavar="PATH", help="host token file copied to guest ~/.config/openclaw/github_token; default ~/.config/openclaw/github_token")
    s.add_argument("--make-default-shell-zsh", action="store_true", help="set the provisioning guest user's default shell to zsh")
    s.set_defaults(func=cmd_clone)

    s = sub.add_parser("iso", aliases=[".iso"], help="create a fresh VM that boots an installer ISO")
    s.add_argument("profile", help="profile to reuse for image/xml dirs, memory/vcpus, network, and hardware template")
    s.add_argument("--iso", required=True, help=ISO_FETCH_HELP)
    s.add_argument("--base", help="base id whose stored template XML should be reused; default is current_base")
    s.add_argument("--template-xml", help="override the profile template XML for this installer VM")
    s.add_argument("--name", help="explicit VM/domain name; default is based on the ISO filename")
    s.add_argument("--disk-size", default="100G", help="new blank qcow2 size, e.g. 60G, 100G, 200G; default 100G")
    s.add_argument("--disk-image", help="explicit output qcow2 path; default is image_dir/NAME.qcow2")
    s.add_argument("--image-dir", help="override profile image_dir")
    s.add_argument("--xml-dir", help="override profile xml_dir")
    s.add_argument("--memory-mib", type=int, help=f"override memory; default {DEFAULT_MEMORY_MIB} MiB (16 GiB), or the profile value if that is larger")
    s.add_argument("--vcpus", type=int)
    s.add_argument("--network", help="override network name")
    s.add_argument("--define", action="store_true")
    s.add_argument("--start", action="store_true")
    s.add_argument("--sudo", action="store_true")
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("--force", action="store_true")
    s.add_argument("--keep", action="store_true", help="keep partial disk/xml files if setup fails")
    s.set_defaults(func=cmd_iso)

    s = sub.add_parser("iso-init", help="create a new bootstrap profile and launch an installer ISO for it")
    s.add_argument("profile", help="new profile name to create")
    s.add_argument("--template-profile", default="lab", help="profile to borrow hardware defaults/template from; default lab; missing bundled examples are installed automatically")
    s.add_argument("--template-base", help="base id in the template profile; default is that profile's current_base")
    s.add_argument("--iso", help=ISO_FETCH_HELP + "; default ~/isos/<profile>.iso")
    s.add_argument("--template-xml", help="override the template profile's stored template XML")
    s.add_argument("--base-id", help="suggested base id to use later with finalize-init; default is the installer disk stem")
    s.add_argument("--name-prefix", help="name prefix for the new profile; default is the new profile name")
    s.add_argument("--name", help="explicit installer VM/domain name; default is based on the ISO filename")
    s.add_argument("--disk-size", default="100G", help="new blank qcow2 size, e.g. 60G, 100G, 200G; default 100G")
    s.add_argument("--disk-image", help="explicit output qcow2 path; default is image_dir/NAME.qcow2")
    s.add_argument("--image-dir", help="override target profile image_dir; default inherits from template profile")
    s.add_argument("--xml-dir", help="override target profile xml_dir; default inherits from template profile")
    s.add_argument("--memory-mib", type=int, help=f"override target profile memory; default {DEFAULT_MEMORY_MIB} MiB (16 GiB), or the template profile value if that is larger")
    s.add_argument("--vcpus", type=int, help="override target profile vcpus; default inherits from template profile")
    s.add_argument("--network", help="override target profile network; default inherits from template profile")
    s.add_argument("--define", action="store_true")
    s.add_argument("--start", action="store_true")
    s.add_argument("--sudo", action="store_true")
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("--force", action="store_true")
    s.add_argument("--keep", action="store_true", help="keep partial disk/xml files and bootstrap profile if setup fails")
    s.add_argument("--no-readonly-base", action="store_true", help="deprecated/no-op; bases are not chmod read-only by default")
    s.set_defaults(func=cmd_iso_init)

    s = sub.add_parser("finalize-init", help="turn a completed iso-init installer VM into the first base of the new profile")
    s.add_argument("profile")
    s.add_argument("--vm", help="installer VM/domain name; default is the most recent iso-installer recorded for this profile")
    s.add_argument("--base-id", help="base id to create; default is the installer disk stem")
    s.add_argument("--base-image", help="override the installer/base disk path; default uses the recorded installer qcow2")
    s.add_argument("--template-xml", help="use this XML as the template source instead of sanitizing the installer domain XML")
    s.add_argument("--sudo", action="store_true", help="use sudo for virsh and chmod/chattr operations")
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("--force", action="store_true")
    s.add_argument("--note")
    s.add_argument("--no-readonly-base", action="store_true", help="deprecated/no-op; bases are not chmod read-only by default")
    s.add_argument("--chmod-readonly-base", action="store_true", help="opt in: chmod the finalized base read-only; not recommended if QEMU needs write locks")
    s.add_argument("--immutable-base", action="store_true", help="also run chattr +i on the finalized base")
    s.set_defaults(func=cmd_finalize_init)

    s = sub.add_parser("guest-customize", aliases=["customize-guest"], help="offline-edit a stopped clone's guest filesystem")
    s.add_argument("profile")
    s.add_argument("--clone", required=True, help="clone/domain name recorded by vmfleet")
    s.add_argument("--image", help="override clone qcow2 path; default comes from vmfleet state")
    s.add_argument("--mac", help="override MAC used for --sync-netplan-mac")
    s.add_argument("--sync-netplan-mac", action="store_true", help="write guest netplan with the clone's current MAC")
    s.add_argument("--netplan-file", default="/etc/netplan/00-installer-config.yaml", help="guest netplan file to write")
    s.add_argument("--netplan-iface", default="enp1s0", help="guest interface name to put in the netplan file; default enp1s0")
    s.add_argument("--dhcp6", action="store_true", help="write dhcp6: true in generated netplan; default is false to avoid network-online boot waits")
    s.add_argument("--netplan-required", action="store_true", help="write optional: false in generated netplan; default optional:true avoids boot hangs")
    s.add_argument("--sudoers-nopasswd", action="append", metavar="USER", help="create /etc/sudoers.d/USER with passwordless sudo; may be repeated")
    s.add_argument("--reset-machine-id", action="store_true", help="offline-reset /etc/machine-id and D-Bus machine-id so clones get unique DHCP/client identity")
    s.add_argument("--hostname", help="set guest OS hostname by writing /etc/hostname and updating /etc/hosts")
    s.add_argument("--enable-serial-console", action="store_true", help="enable virsh console via libvirt ttyS0 serial/console devices and serial-getty@ttyS0")
    s.add_argument("--write-file", action="append", metavar="GUEST_PATH=HOST_FILE", help="generic offline guest upload; may be repeated")
    s.add_argument("--write-text", action="append", metavar="GUEST_PATH=TEXT", help="generic offline guest text write; may be repeated")
    s.add_argument("--provision", metavar="INI", help="INI provisioning recipe used by --install-* and --make-default-shell-zsh")
    s.add_argument("--guest-user", help="override [guest] user from the provisioning recipe")
    s.add_argument("--install-packages", action="store_true", help="install [packages] items from --provision before first boot")
    s.add_argument("--install-configs", action="store_true", help="install [configs] host-to-guest files from --provision")
    s.add_argument("--install-extras", action="store_true", help="run [extras], copy [plugins], [extra-configs], and [extra-dirs] from --provision; review the recipe first")
    s.add_argument("--openclaw-extras", action="store_true", help="OpenClaw guest setup: zsh completion, nvm+Node 26, npm openclaw@latest, ~/.config/openclaw, and copy host GitHub token if present")
    s.add_argument("--openclaw-github-token-file", metavar="PATH", help="host token file copied to guest ~/.config/openclaw/github_token; default ~/.config/openclaw/github_token")
    s.add_argument("--make-default-shell-zsh", action="store_true", help="set the provisioning guest user's default shell to zsh")
    s.add_argument("--sudo", action="store_true", help="use sudo for virt-customize and virsh inspection")
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("--force", action="store_true", help="allow customization even if virsh reports the domain is running")
    s.set_defaults(func=cmd_guest_customize)

    s = sub.add_parser("record-clone", aliases=["adopt-clone"], help="record an existing clone/domain in vmfleet state")
    s.add_argument("profile")
    s.add_argument("--name", required=True, help="existing VM/domain name to record")
    s.add_argument("--base", help="base id to associate with this clone; default is current_base")
    s.add_argument("--image", help="qcow2 path; default is profile image_dir/NAME.qcow2")
    s.add_argument("--xml", help="libvirt XML path; default is profile xml_dir/NAME.xml")
    s.add_argument("--sudo", action="store_true", help="use sudo when asking virsh for domain state")
    s.add_argument("--replace", action="store_true", help="replace an existing record for the same profile/name")
    s.add_argument("--force", action="store_true", help="record even if image/xml files are not found")
    s.set_defaults(func=cmd_record_clone)

    s = sub.add_parser("fix-uefi", help="install EFI/BOOT/BOOTX64.EFI fallback loader into a clone/base/image")
    s.add_argument("profile")
    target = s.add_mutually_exclusive_group(required=True)
    target.add_argument("--clone", help="recorded clone/domain name to repair; safest for testing")
    target.add_argument("--base", help="base id to repair; refuses if recorded clones depend on it unless --force")
    target.add_argument("--image", help="explicit qcow/raw image path to repair")
    s.add_argument("--loader", action="append", help="guest EFI loader path to copy; may be repeated; default checks Ubuntu/Debian/Fedora shim/grub paths")
    s.add_argument("--fallback", default=EFI_FALLBACK_PATH, help=f"guest fallback path to create; default {EFI_FALLBACK_PATH}")
    s.add_argument("--overwrite", action="store_true", help="replace fallback if it already exists")
    s.add_argument("--no-backup", action="store_true", help="do not make a host-side qcow backup before editing")
    s.add_argument("--include-installers", action="store_true", help="allow --clone to target iso-installer/bootstrap records")
    s.add_argument("--sudo", action="store_true", help="use sudo for guestfish/cp/virsh")
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("--force", action="store_true", help="allow risky operations, such as editing a running clone or base with dependents")
    s.add_argument("--yes", action="store_true", help="required for actual disk modification")
    s.set_defaults(func=cmd_fix_uefi)

    s = sub.add_parser("delete-base", aliases=["rm-base"], help="delete a base generation safely")
    s.add_argument("profile")
    s.add_argument("--base", required=True, help="base id to delete")
    s.add_argument("--sudo", action="store_true", help="use sudo when removing the base image")
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("--yes", action="store_true", help="actually delete; required unless --dry-run is used")
    s.add_argument("--force", action="store_true", help="allow deletion with dependent clones and allow deleting template XML outside vmfleet's template store")
    s.add_argument("--force-current", action="store_true", help="allow deleting the current base; optionally use --new-current")
    s.add_argument("--new-current", help="base id to make current if deleting the current base")
    s.add_argument("--keep-image", action="store_true", help="remove the profile base record but keep the qcow2 image")
    s.add_argument("--keep-template", action="store_true", help="remove the profile base record but keep the stored template XML")
    s.add_argument("--keep-profile-entry", action="store_true", help="delete files but keep the base entry in the profile JSON")
    s.set_defaults(func=cmd_delete_base)

    s = sub.add_parser("delete-clone", aliases=["rm-clone"], help="delete a clone/domain, its disk/XML, and its vmfleet record")
    s.add_argument("profile")
    s.add_argument("--name", required=True, help="clone/domain name to delete")
    s.add_argument("--image", help="override qcow2 path; default comes from state or image_dir/NAME.qcow2")
    s.add_argument("--xml", help="override XML path; default comes from state or xml_dir/NAME.xml")
    s.add_argument("--sudo", action="store_true")
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("--yes", action="store_true", help="required for actual deletion")
    s.add_argument("--destroy", action="store_true", help="power off the domain immediately if it is running")
    s.add_argument("--force", action="store_true", help="continue even if state/files are missing where safe")
    s.add_argument("--keep-domain", action="store_true", help="do not undefine the libvirt domain")
    s.add_argument("--keep-disk", action="store_true", help="do not remove the qcow2 disk")
    s.add_argument("--keep-xml", action="store_true", help="do not remove the XML file")
    s.add_argument("--keep-state", action="store_true", help="do not remove vmfleet's state record")
    s.add_argument("--include-installers", action="store_true", help="allow deleting iso-installer/bootstrap records too")
    s.set_defaults(func=cmd_delete_clone)

    s = sub.add_parser("note-clone", aliases=["set-clone-note", "annotate-clone"], help="set, edit, or clear a note on an existing clone")
    s.add_argument("profile")
    s.add_argument("--name", required=True, help="clone/domain name to annotate")
    s.add_argument("--note", help="one-line or quoted multi-line clone note")
    s.add_argument("--note-file", help="read clone note from a file; # comment lines are ignored")
    s.add_argument("--edit-note", action="store_true", help="open $VISUAL/$EDITOR for a commit-message-style clone note")
    s.add_argument("--clear", action="store_true", help="clear the note")
    s.set_defaults(func=cmd_note_clone)

    s = sub.add_parser("clones", help="list clones recorded in state")
    s.add_argument("profile")
    s.add_argument("--base")
    s.add_argument("--all", action="store_true", help="show clones plus installer/bootstrap records")
    s.add_argument("--installers", action="store_true", help="show only ISO installer/bootstrap records")
    s.set_defaults(func=cmd_clones)

    s = sub.add_parser("history", aliases=["log"], help="show base/promotion history for a profile")
    s.add_argument("profile")
    s.add_argument("--verbose", "-v", action="store_true", help="show full multi-line notes and image paths")
    s.add_argument("--reverse", action="store_true", help="show newest first")
    s.set_defaults(func=cmd_history)

    s = sub.add_parser("promote", help="flatten an existing clone into a new base generation")
    s.add_argument("profile")
    s.add_argument("--clone", required=True, help="clone/domain name recorded by vmfleet")
    s.add_argument("--id", required=True, help="new base id, e.g. 20250517-opencl")
    s.add_argument("--output", help="output qcow2 path; default is image_dir/name_prefix-base-ID.qcow2")
    s.add_argument("--make-current", action="store_true")
    s.add_argument("--sudo", action="store_true")
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("--force", action="store_true")
    s.add_argument("--yes", action="store_true")
    s.add_argument("--note", help="one-line or quoted multi-line promotion note")
    s.add_argument("--note-file", help="read promotion note from a file; # comment lines are ignored")
    s.add_argument("--edit-note", action="store_true", help="open $VISUAL/$EDITOR for a commit-message-style promotion note")
    s.add_argument("--no-readonly-base", action="store_true", help="deprecated/no-op; bases are not chmod read-only by default")
    s.add_argument("--chmod-readonly-base", action="store_true", help="opt in: chmod the new promoted base read-only; not recommended if QEMU needs write locks")
    s.add_argument("--immutable-base", action="store_true", help="also run chattr +i on the new base")
    s.set_defaults(func=cmd_promote)

    s = sub.add_parser("set-template", help="copy/store a template XML snapshot for one or more bases")
    s.add_argument("profile")
    s.add_argument("--base", help="base id; default is profile current_base")
    s.add_argument("--all", action="store_true", help="apply this template to all bases in the profile")
    s.add_argument("--template-xml", required=True, help="path to libvirt domain XML template")
    s.add_argument("--sudo", action="store_true", help="use sudo to read the source template if needed")
    s.set_defaults(func=cmd_set_template)

    s = sub.add_parser("doctor", help="check that profile paths exist and bases are locked as expected")
    s.add_argument("profile")
    s.set_defaults(func=cmd_doctor)

    s = sub.add_parser("reset-profile", help="remove vmfleet bookkeeping for one profile; does not delete VMs or images")
    s.add_argument("profile")
    s.add_argument("--yes", action="store_true", help="actually remove the bookkeeping")
    s.set_defaults(func=cmd_reset_profile)

    s = sub.add_parser("show", help="dump a profile JSON")
    s.add_argument("profile")
    s.set_defaults(func=cmd_show)

    return p


def main() -> int:
    args = build_parser().parse_args()
    args.func(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
