"""Reset a node's chain back to genesis, keeping the wallet and configuration.

This throws away the blockchain: every block, transaction, address index and
UTXO the node has is deleted, and the node starts again from block 0 (the
genesis block built into the software).  It is destructive and there is no
undo, so it refuses to do anything until it is told twice, and it always
leaves a backup on disk unless explicitly told not to.

What is *kept*, because it is not part of the chain:

* the wallet file, so the keys and the mining address keep working,
* ``rpc.token``, so anything holding the token still works,
* the public-node list, so a node does not have to be re-chosen.

What is *deleted*: the chain database and its write-ahead log.  Everything the
node knows is derived from the chain, so this is the whole of the state.

Usage::

    # See what would happen, change nothing.
    uv run python tools/reset_chain.py --datadir /var/lib/scarletcoin

    # Actually do it.  Stops the node, wipes the chain, leaves a backup.
    uv run python tools/reset_chain.py --datadir /var/lib/scarletcoin --yes

    # Also restart the node afterwards and wait for a block.
    uv run python tools/reset_chain.py --datadir /var/lib/scarletcoin --yes --restart

The datadir is the same one the node is given with ``--datadir``; the chain
lives in ``<datadir>/<network>/``.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

#: Files that make up the chain itself.  Removing these and nothing else is
#: what "back to block 0" means: the node writes genesis again on next start.
CHAIN_FILES = ("chain.sqlite3", "chain.sqlite3-wal", "chain.sqlite3-shm")

#: Files worth keeping across a reset, and what they are for.  Listed only so
#: the script can report them; it never touches them.
KEEP_FILES = {
    "node.json": "the node this machine connects to",
    "peers.json": "remembered peers",
    "rpc.token": "the RPC token clients authenticate with",
}

#: Directories under the datadir that are not chain state.
KEEP_DIRS = ("backups",)

SERVICES = ("scarlet-node", "scarlet-miner", "scarletcoin-stratum")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="reset_chain",
        description=(
            "Delete a node's blockchain and start again from block 0, keeping "
            "the wallet, the RPC token and the node configuration."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "This is destructive and cannot be undone.  It prints what it would "
            "do unless --yes is given.\n"
        ),
    )
    parser.add_argument(
        "--datadir",
        required=True,
        help="the node's data directory (the value passed to --datadir)",
    )
    parser.add_argument(
        "--network",
        default="mainnet",
        help="network subdirectory to reset (default: mainnet)",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="actually delete; without this the script only reports",
    )
    parser.add_argument(
        "--no-backup",
        action="store_true",
        help="do not keep a copy of the chain before deleting it",
    )
    parser.add_argument(
        "--restart",
        action="store_true",
        help="restart the node afterwards (and the miner and pool if present)",
    )
    parser.add_argument(
        "--service-manager",
        default="rc-service",
        help="command used to stop and start services (default: rc-service)",
    )
    parser.add_argument(
        "--wallet",
        default=None,
        help="wallet file to check is present and untouched (optional)",
    )
    return parser.parse_args(argv)


def human_bytes(count: int) -> str:
    """Format a byte count for a person to read."""
    size = float(count)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return f"{size:.1f} TB"  # pragma: no cover - unreachable, keeps the type simple


def chain_dir(datadir: Path, network: str) -> Path:
    return datadir / network


def present_chain_files(directory: Path) -> list[Path]:
    """Chain files that exist, in a stable order."""
    return [directory / name for name in CHAIN_FILES if (directory / name).is_file()]


def wallet_summary(path: Path) -> str:
    """Describe a wallet file without printing anything secret.

    Only the public shape is reported: printing a seed or a private key into a
    terminal, a log or a paste is how wallets get lost.
    """
    try:
        data = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError) as exc:
        return f"{path} (could not be read: {exc})"
    if not isinstance(data, dict):
        return f"{path} (unexpected format)"
    network = data.get("network", "?")
    addresses = data.get("addresses") or []
    encrypted = "encrypted" if data.get("encrypted") else "not encrypted"
    return f"{path} (network {network}, {len(addresses)} keys, {encrypted})"


def run_service(manager: str, action: str, service: str) -> bool:
    """Run a service command, returning whether it appears to have worked."""
    try:
        result = subprocess.run(
            [manager, service, action],
            capture_output=True,
            text=True,
            timeout=120,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"    could not {action} {service}: {exc}")
        return False
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip().splitlines()
        print(f"    {action} {service}: {detail[0] if detail else 'failed'}")
        return False
    print(f"    {action} {service}: ok")
    return True


def service_exists(manager: str, service: str) -> bool:
    """Whether the service is known to the service manager."""
    try:
        result = subprocess.run(
            [manager, service, "status"],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    # OpenRC's status is unreliable across versions, so treat "it answered at
    # all without complaining the service is unknown" as existing.
    blob = f"{result.stdout}{result.stderr}".lower()
    return "does not exist" not in blob and "not found" not in blob


def stop_everything(manager: str) -> list[str]:
    """Stop the services that hold the chain open, returning the ones stopped.

    The database must not be open while it is deleted: a running node would
    keep writing to a file that no longer has a name, and the miner would keep
    asking a node that is going away.
    """
    stopped = []
    # The miner and pool first: they only talk to the node, and stopping them
    # after it would leave them retrying against nothing.
    for service in ("scarlet-miner", "scarletcoin-stratum", "scarlet-node"):
        if service_exists(manager, service) and run_service(manager, "stop", service):
            stopped.append(service)
    return stopped


def start_everything(manager: str) -> None:
    """Start the services again, node first."""
    for service in ("scarlet-node", "scarlet-miner", "scarletcoin-stratum"):
        if service_exists(manager, service):
            run_service(manager, "start", service)


def backup_chain(files: list[Path], datadir: Path, network: str) -> Path | None:
    """Copy the chain aside so a mistake is recoverable.

    Returns the directory the copies went into, or ``None`` if there was
    nothing to copy or the copy failed.  A failed backup stops the reset: the
    whole point of taking one is that the reset does not proceed without it.
    """
    if not files:
        return None
    stamp = time.strftime("%Y%m%d-%H%M%S")
    target = datadir / network / "backups" / stamp
    try:
        target.mkdir(parents=True, exist_ok=True)
        for path in files:
            shutil.copy2(path, target / path.name)
    except OSError as exc:
        print(f"  backup failed: {exc}")
        print("  refusing to continue without a backup (use --no-backup to override)")
        raise SystemExit(1) from exc
    return target


def delete_chain(files: list[Path]) -> int:
    """Remove the chain files, returning how many bytes were freed."""
    freed = 0
    for path in files:
        try:
            freed += path.stat().st_size
            path.unlink()
        except OSError as exc:
            print(f"    could not delete {path.name}: {exc}")
            raise SystemExit(1) from exc
    return freed


def describe(directory: Path, files: list[Path], datadir: Path, wallet: Path | None) -> None:
    """Print the current state, so the operator knows what is at stake."""
    print("Chain directory:", directory)
    if files:
        total = sum(path.stat().st_size for path in files)
        print(f"Chain files ({human_bytes(total)} total):")
        for path in files:
            print(f"  {human_bytes(path.stat().st_size):>10}  {path.name}")
    else:
        print("Chain files: none (already reset?)")

    kept = [name for name in KEEP_FILES if (directory / name).is_file()]
    if kept:
        print("Kept:")
        for name in kept:
            print(f"  {name:<16} {KEEP_FILES[name]}")

    if wallet is not None:
        print("Wallet:", wallet_summary(wallet))
        if not wallet.is_file():
            print("  warning: that wallet file does not exist")

    if datadir.exists():
        others = [
            entry.name
            for entry in sorted(datadir.iterdir())
            if entry.is_dir() and entry.name not in KEEP_DIRS
        ]
        if len(others) > 1:
            print("Other networks in this datadir (not touched):", ", ".join(others))


def wait_for_node(datadir: Path, network: str, timeout: float = 120.0) -> bool:
    """Wait for a restarted node to answer and report its height.

    Uses the node's own client so the script cannot disagree with the wallet
    about what "the node is up" means.  A node that is up but still at block 0
    is exactly the intended result, so only answering matters.
    """
    try:
        from scarletcoin.cli_common import RpcClient, read_rpc_token
    except ImportError:  # pragma: no cover - only when run outside a checkout
        print("  (cannot import scarletcoin; skipping the liveness check)")
        return True
    token = read_rpc_token(datadir, network) or ""
    client = RpcClient("http://127.0.0.1:20332", token=token or None, timeout=10.0)
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            info = client.getinfo()
        except Exception:
            time.sleep(2)
            continue
        height = info.get("height")
        print(f"  node is up: version {info.get('version')}, height {height}")
        if height == 0:
            print("  chain is at genesis, as intended")
        return True
    print(f"  node did not answer within {timeout:.0f}s")
    return False


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    datadir = Path(args.datadir).expanduser()
    directory = chain_dir(datadir, args.network)
    wallet = Path(args.wallet).expanduser() if args.wallet else None

    if not directory.is_dir():
        print(f"no such network directory: {directory}", file=sys.stderr)
        return 2

    print("ScarletCoin chain reset")
    print("=" * 60)
    describe(directory, present_chain_files(directory), datadir, wallet)
    print("=" * 60)

    files = present_chain_files(directory)
    if not files:
        print("Nothing to reset: there is no chain here.")
        return 0

    if not args.yes:
        print("This was a dry run.  Nothing was changed.")
        print("Re-run with --yes to delete the chain above and start at block 0.")
        return 0

    if wallet is not None and not wallet.is_file():
        print("Refusing to reset: the wallet file is missing.", file=sys.stderr)
        print("A reset keeps the wallet, so it should exist; check --wallet.", file=sys.stderr)
        return 2

    print("Stopping services...")
    stopped = stop_everything(args.service_manager)
    if not stopped:
        print("  no services were stopped (continuing)")

    if not args.no_backup:
        print("Backing up the chain...")
        where = backup_chain(files, datadir, args.network)
        if where is not None:
            print(f"  copy kept in {where}")

    print("Deleting the chain...")
    freed = delete_chain(files)
    print(f"  removed {human_bytes(freed)}")

    print("Done.  The node will write a fresh genesis block on next start.")
    if wallet is not None:
        print(f"Wallet untouched: {wallet_summary(wallet)}")

    if args.restart:
        print("Starting services...")
        start_everything(args.service_manager)
        print("Waiting for the node...")
        wait_for_node(datadir, args.network)
    else:
        print("Start the node when ready, for example:")
        print(f"  {args.service_manager} scarlet-node start")
        print(f"  {args.service_manager} scarlet-miner start")

    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
