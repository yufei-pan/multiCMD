import shutil

import pytest

import multiCMD
from conftest import loopback_ping_works
from multiCMD import ping

needs_ping = pytest.mark.skipif(shutil.which("ping") is None or not loopback_ping_works(), reason="ping not installed, or loopback ping failed")
pytestmark = pytest.mark.ping


def test_a_ping_with_no_answer_yet_is_not_an_answer(monkeypatch):
	# a dry run pings nothing: up to 1.84 it answered True for every host, as a call that does not wait did
	assert ping("127.0.0.1", dry_run=True) is None
	assert ping(["127.0.0.1", "no-such-host.invalid"], dry_run=True) == [None, None]
	# ( what run_commands() returns for one that has not ended )
	monkeypatch.setattr(multiCMD, 'run_commands', lambda commands, **kwargs: [None] * len(commands))
	assert ping("127.0.0.1", wait_for_return=False) is None


@needs_ping
def test_ping_single_true_false():
	assert ping("127.0.0.1", timeout=2, quiet=True) is True


@needs_ping
def test_ping_list_true_false():
	assert ping(["127.0.0.1", "127.0.0.1"], timeout=2, quiet=True) == [True, True]


@needs_ping
def test_ping_raw_return_codes():
	rcs = ping(
		["127.0.0.1"],
		timeout=2,
		quiet=True,
		return_true_false=False,
		return_code_only=True,
	)
	assert rcs == [0]
