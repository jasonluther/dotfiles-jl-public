"""Tests for `wake`, the Wake-on-LAN sender."""

import os
import subprocess
import time
from pathlib import Path

WAKE = Path(__file__).resolve().parent.parent / "dot_local/bin/executable_wake"


def test_sends_three_rounds_a_second_apart(tmp_path):
    # One packet can be lost (switch still learning, NIC just armed); three a
    # second apart is the usual WoL practice. Loopback keeps it off the LAN.
    start = time.monotonic()
    out = subprocess.run(
        [str(WAKE), "-b", "127.0.0.1", "aa:bb:cc:dd:ee:ff"],
        capture_output=True,
        text=True,
        check=True,
        env={**os.environ, "HOME": str(tmp_path), "XDG_CONFIG_HOME": str(tmp_path)},
    ).stdout
    elapsed = time.monotonic() - start

    sent = [line for line in out.splitlines() if "magic packet" in line]
    assert len(sent) == 3, out
    assert elapsed >= 2.0
