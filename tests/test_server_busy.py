#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Mazda's server overloaded (HTTP 5xx/429, DynamoDB throughput exceeded, as right after a
map release): a clear message instead of "authentication refused", retries only on calls that change
nothing, and never a retry of /security (it issues a license). Offline: the HTTP layer is simulated.
Usage: python3 tests/test_server_busy.py
"""
import contextlib
import importlib.util
import io
import json
import os
import sys
import tempfile
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
os.environ["MAZDA_MAP_DATA"] = tempfile.mkdtemp(prefix="mazda-test-profiles-")   # never the real profile
sys.path.insert(0, str(HERE.parent))
spec = importlib.util.spec_from_file_location("gen7map.busy_core_copy", HERE.parent / "gen7map" / "core.py")
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)          # own copy: test_simulation's mocks replace the methods tested here
m.time.sleep = lambda s: None
m.BUSY_WAITS = (0, 0)

DYNAMO = ("Error in promise: DynamoDB AWS Error (Unknown): ProvisionedThroughputExceededException: The level "
          "of configured provisioned throughput for the table was exceeded.")


def api_with(responses):
    """Api whose HTTP layer answers from the list (status, body) in order; records each call's URL."""
    api = m.Api(m.Secrets())
    api.area, api.pid = "eu", "7GEN "
    api.s.area_key = lambda area: "KEY"   # the real keys need the SUM from GetToolVersion
    api.s.tmi_key = lambda: "KEY"
    calls = []

    def request(url, data, headers):
        calls.append(url.split("?")[0].rsplit("/", 1)[-1])
        return responses[min(len(calls), len(responses)) - 1]
    api._request = request
    return api, calls


def j(**kw):
    return json.dumps(kw)


def case_auth_throughput_exceeded(root):
    api, calls = api_with([(200, j(result_code=2999, result_detail=DYNAMO))])
    try:
        api.auth(b"A" * 128, m.Cid(bytes.fromhex("0941503747454E2010123456780161FD")))
        raise AssertionError("should fail")
    except m.ServerBusy as e:
        assert "overloaded" in str(e) and "not a problem with your card" in str(e), e
        assert "ProvisionedThroughputExceeded" in str(e), e
    assert calls == ["auth"] * (len(m.BUSY_WAITS) + 1), calls


def case_info_500_then_ok(root):
    api, calls = api_with([(500, "Error in getCidPropertyPromise"),
                           (200, j(result_code=0, map_all_update_term="2027-01-01T00:00:00.000Z"))])
    assert api.info("TOKEN")["map_all_update_term"].startswith("2027"), "the retry succeeds"
    assert calls == ["info", "info"], calls


def case_security_never_retried(root):
    api, calls = api_with([(503, "Service Unavailable")])
    try:
        api.security("TOKEN", "26Q2042003")
        raise AssertionError("should fail")
    except m.ServerBusy:
        pass
    assert calls == ["security"], f"/security issues a license: one call only, got {calls}"


def case_other_errors_unchanged(root):
    api, _ = api_with([(403, "Forbidden")])
    for fn in (lambda: api.info("T"), lambda: api.sd_info("h")):
        try:
            fn()
            raise AssertionError("should fail")
        except m.ServerBusy:
            raise AssertionError("403 is not 'server busy'")
        except m.Fail:
            pass
    api, calls = api_with([(200, j(result_code=1, result_detail="invalid lcf"))])
    try:
        api.auth(b"A" * 128, m.Cid(bytes.fromhex("0941503747454E2010123456780161FD")))
        raise AssertionError("should fail")
    except m.ServerBusy:
        raise AssertionError("a refused LCF is not 'server busy'")
    except m.Fail as e:
        assert "invalid lcf" in str(e) and calls == ["auth"], (e, calls)


def case_mapmanage_busy(root):
    api, calls = api_with([(429, "Too Many Requests")])
    try:
        api.map_info("26Q1032523")
        raise AssertionError("should fail")
    except m.ServerBusy:
        pass
    assert calls == ["GetMapInfo"] * (len(m.BUSY_WAITS) + 1), calls


def case_prepare_says_busy_not_refused(root):
    """The auth loop over the card's LCFs must not turn 'server busy' into 'authentication refused'."""
    sd = root / "sd"
    (sd / "MAP").mkdir(parents=True)
    (sd / "MAP/m7g.lcf").write_bytes(b"A" * 128)
    (sd / "MAP/m7g_2.lcf").write_bytes(b"B" * 128)
    m.Api.tool_version = lambda self, ov: "2.1.1"
    tried = []

    def auth(self, lcf, cid):
        tried.append(lcf[:1])
        raise m.server_busy("auth", DYNAMO)
    m.Api.auth = auth
    args = m.build_parser().parse_args(["--cid", "0941503747454E2010123456780161FD", "check", "--sd", str(sd)])
    s = m.Session(args)
    try:
        s.prepare()
        raise AssertionError("should fail")
    except m.ServerBusy as e:
        assert "refused" not in str(e), e
    assert len(tried) == 1, f"stops at the first busy answer, does not try every LCF: {tried}"


CASES = [("auth: DynamoDB throughput exceeded -> ServerBusy, retried", case_auth_throughput_exceeded),
         ("info: HTTP 500 then OK -> the retry succeeds", case_info_500_then_ok),
         ("security: busy -> never retried (issues a license)", case_security_never_retried),
         ("other errors (403, refused LCF) stay plain failures", case_other_errors_unchanged),
         ("GetMapInfo: 429 -> ServerBusy, retried", case_mapmanage_busy),
         ("prepare: busy is not 'authentication refused'", case_prepare_says_busy_not_refused)]

if __name__ == "__main__":
    ok = 0
    for name, fn in CASES:
        with tempfile.TemporaryDirectory() as td:
            buf = io.StringIO()
            try:
                with contextlib.redirect_stdout(buf):
                    fn(Path(td))
                print(f"PASS  {name}"); ok += 1
            except BaseException:
                print(f"FAIL  {name}\n{buf.getvalue()[-3000:]}{traceback.format_exc()}")
    print(f"\n{ok}/{len(CASES)} cases passed")
    sys.exit(0 if ok == len(CASES) else 1)
