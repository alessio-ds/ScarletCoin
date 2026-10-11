"""Tests for the chain reset tool.

The tool deletes a blockchain, so the tests care most about what it *keeps*:
getting the deletion wrong is recoverable from a backup, but losing a wallet
file or an RPC token is not.
"""

from __future__ import annotations

import json

import pytest
from tools.reset_chain import (
    CHAIN_FILES,
    backup_chain,
    chain_dir,
    delete_chain,
    human_bytes,
    main,
    present_chain_files,
    wallet_summary,
)


@pytest.fixture
def datadir(tmp_path):
    """A datadir laid out like the server's, with a chain and a wallet."""
    directory = tmp_path / "scarletcoin" / "mainnet"
    directory.mkdir(parents=True)
    (directory / "chain.sqlite3").write_bytes(b"x" * 4096)
    (directory / "chain.sqlite3-wal").write_bytes(b"y" * 512)
    (directory / "chain.sqlite3-shm").write_bytes(b"z" * 64)
    (directory / "node.json").write_text('{"rpc_url": "http://127.0.0.1:20332"}')
    (directory / "rpc.token").write_text("a-token")
    (directory / "peers.json").write_text("[]")
    wallet = tmp_path / "wallet.json"
    wallet.write_text(
        json.dumps(
            {
                "version": 2,
                "network": "mainnet",
                "encrypted": False,
                "addresses": [{"a": 1}, {"a": 2}],
            }
        )
    )
    return tmp_path / "scarletcoin", wallet


class TestReporting:
    def test_only_chain_files_are_listed(self, datadir):
        root, _wallet = datadir
        found = {path.name for path in present_chain_files(chain_dir(root, "mainnet"))}
        assert found == set(CHAIN_FILES)
        # The things that must survive are not in the deletion set.
        assert "node.json" not in found
        assert "rpc.token" not in found

    def test_sizes_are_readable(self):
        assert human_bytes(0) == "0 B"
        assert human_bytes(1023) == "1023 B"
        assert human_bytes(2048) == "2.0 KB"

    def test_wallet_summary_never_leaks_secrets(self, tmp_path):
        wallet = tmp_path / "wallet.json"
        wallet.write_text(
            json.dumps(
                {
                    "version": 2,
                    "network": "mainnet",
                    "encrypted": False,
                    "seed": "DEADBEEF" * 8,
                    "addresses": [{"a": 1}],
                }
            )
        )
        text = wallet_summary(wallet)
        assert "DEADBEEF" not in text
        assert "1 keys" in text
        assert "mainnet" in text

    def test_wallet_summary_survives_an_unreadable_file(self, tmp_path):
        broken = tmp_path / "wallet.json"
        broken.write_text("not json")
        assert "could not be read" in wallet_summary(broken)


class TestDeletion:
    def test_backup_copies_the_chain(self, datadir):
        root, _wallet = datadir
        directory = chain_dir(root, "mainnet")
        files = present_chain_files(directory)
        where = backup_chain(files, root, "mainnet")
        assert where is not None
        assert (where / "chain.sqlite3").read_bytes() == b"x" * 4096
        # A backup must not remove the original.
        assert (directory / "chain.sqlite3").is_file()

    def test_delete_removes_only_the_chain(self, datadir):
        root, wallet = datadir
        directory = chain_dir(root, "mainnet")
        freed = delete_chain(present_chain_files(directory))
        assert freed > 0
        for name in CHAIN_FILES:
            assert not (directory / name).exists()
        # Everything that is not the chain is still there.
        assert (directory / "node.json").is_file()
        assert (directory / "rpc.token").read_text() == "a-token"
        assert (directory / "peers.json").is_file()
        assert wallet.is_file()


class TestCli:
    def test_a_dry_run_changes_nothing(self, datadir, capsys):
        root, wallet = datadir
        code = main(["--datadir", str(root), "--wallet", str(wallet)])
        assert code == 0
        assert "dry run" in capsys.readouterr().out
        assert (chain_dir(root, "mainnet") / "chain.sqlite3").is_file()

    def test_yes_deletes_and_keeps_the_wallet(self, datadir, capsys):
        root, wallet = datadir
        before = wallet.read_text()
        code = main(["--datadir", str(root), "--wallet", str(wallet), "--yes"])
        assert code == 0
        out = capsys.readouterr().out
        assert "Backing up the chain" in out
        assert not (chain_dir(root, "mainnet") / "chain.sqlite3").exists()
        assert wallet.read_text() == before
        assert (chain_dir(root, "mainnet") / "rpc.token").read_text() == "a-token"

    def test_no_backup_skips_the_copy(self, datadir, capsys):
        root, wallet = datadir
        code = main(["--datadir", str(root), "--wallet", str(wallet), "--yes", "--no-backup"])
        assert code == 0
        assert "Backing up" not in capsys.readouterr().out
        assert not (chain_dir(root, "mainnet") / "backups").exists()

    def test_a_missing_wallet_stops_the_reset(self, datadir, capsys):
        """Losing the keys is the one outcome a reset must never cause."""
        root, _wallet = datadir
        code = main(["--datadir", str(root), "--wallet", str(root / "nope.json"), "--yes"])
        assert code == 2
        assert "Refusing to reset" in capsys.readouterr().err
        assert (chain_dir(root, "mainnet") / "chain.sqlite3").is_file()

    def test_an_unknown_datadir_is_an_error(self, tmp_path, capsys):
        code = main(["--datadir", str(tmp_path / "absent")])
        assert code == 2
        assert "no such network directory" in capsys.readouterr().err

    def test_an_already_reset_datadir_is_harmless(self, datadir, capsys):
        root, wallet = datadir
        directory = chain_dir(root, "mainnet")
        delete_chain(present_chain_files(directory))
        code = main(["--datadir", str(root), "--wallet", str(wallet), "--yes"])
        assert code == 0
        assert "Nothing to reset" in capsys.readouterr().out
