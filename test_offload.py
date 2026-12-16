#!/usr/bin/env python3
#
# SPDX-FileCopyrightText: 2026 Peter Lemenkov <lemenkov@gmail.com>
# SPDX-License-Identifier: MIT
#
"""Unit tests for the analytical eth_getLogs offload routing (feature (c)).

Covers the classifier (_resolve_historical_to_block, _should_offload_getlogs) and
the proxy_handler dispatch branch, with no node, no Parquet backend and no
network — pure logic against a fake request. Run: python3 test_offload.py
"""

import asyncio
import importlib.util
import json
import os
from importlib.machinery import SourceFileLoader

HERE = os.path.dirname(os.path.abspath(__file__))
# The proxy is an extensionless script, so load it via an explicit source loader.
_loader = SourceFileLoader("erigon_proxy_mod", os.path.join(HERE, "erigon_proxy"))
spec = importlib.util.spec_from_loader(_loader.name, _loader)
ep = importlib.util.module_from_spec(spec)
_loader.exec_module(ep)

TIP = 1_000_000
LAG = 64
HORIZON = TIP - LAG  # 999_936: toBlock <= this is offloadable


def make_proxy(backend="http://analytical:8600", tip=TIP, lag=LAG):
    cfg = ep.ProxyConfig(
        servers=["http://127.0.0.1:8545"],
        analytical_backend=backend,
        analytical_finality_lag=lag,
    )
    p = ep.HTTPProxy(cfg)
    p.health_monitor.current_block = tip
    s = p.health_monitor.servers[0]
    s.is_healthy = True
    s.block = tip
    return p


def getlogs_params(**filt):
    return [filt]


class FakeRequest:
    """Minimal duck-typed stand-in for aiohttp web.Request for proxy_handler."""

    def __init__(self, body: bytes, headers=None):
        self._body = body
        self.headers = headers or {}
        self.path_qs = "/"
        self.method = "POST"

    async def read(self):
        return self._body


failures = []


def check(name, cond):
    print(f"  {'PASS' if cond else 'FAIL'}  {name}")
    if not cond:
        failures.append(name)


def test_resolve():
    print("\n[_resolve_historical_to_block]")
    p = make_proxy()
    r = p._resolve_historical_to_block
    check("hex toBlock -> int", r(getlogs_params(toBlock=hex(500))) == 500)
    check(
        "earliest -> 0",
        r(getlogs_params(fromBlock="earliest", toBlock="earliest")) == 0,
    )
    check("latest -> None", r(getlogs_params(toBlock="latest")) is None)
    check("pending -> None", r(getlogs_params(toBlock="pending")) is None)
    check("safe -> None", r(getlogs_params(toBlock="safe")) is None)
    check("finalized -> None", r(getlogs_params(toBlock="finalized")) is None)
    check("missing toBlock -> None", r(getlogs_params(fromBlock=hex(1))) is None)
    check(
        "blockHash filter -> None",
        r(getlogs_params(blockHash="0x" + "ab" * 32)) is None,
    )
    check("no params -> None", r([]) is None)
    check("non-dict filter -> None", r(["0xdeadbeef"]) is None)
    check("garbage toBlock -> None", r(getlogs_params(toBlock="soon")) is None)


def test_should_offload():
    print("\n[_should_offload_getlogs]")
    p = make_proxy()
    s = p._should_offload_getlogs
    check(
        "historical (below horizon) -> offload",
        s(getlogs_params(toBlock=hex(HORIZON - 1))) is True,
    )
    check(
        "exactly at horizon -> offload", s(getlogs_params(toBlock=hex(HORIZON))) is True
    )
    check(
        "one past horizon (tip region) -> node",
        s(getlogs_params(toBlock=hex(HORIZON + 1))) is False,
    )
    check("at tip -> node", s(getlogs_params(toBlock=hex(TIP))) is False)
    check("latest -> node", s(getlogs_params(toBlock="latest")) is False)

    off = make_proxy(backend="")  # feature disabled
    check(
        "backend unset -> never offload",
        off._should_offload_getlogs(getlogs_params(toBlock=hex(1))) is False,
    )

    notip = make_proxy(tip=None)
    notip.health_monitor.current_block = None
    check(
        "tip unknown -> node",
        notip._should_offload_getlogs(getlogs_params(toBlock=hex(1))) is False,
    )


def test_dispatch():
    print("\n[proxy_handler dispatch]")

    async def run():
        # Historical getLogs -> _forward_to_analytical, returns its response.
        p = make_proxy()
        calls = {"offload": 0, "node": 0}

        async def fake_offload(data, headers, rpc_params):
            calls["offload"] += 1
            return ep.web.Response(status=200, body=b'{"result":"FROM_ANALYTICAL"}')

        async def fake_try(*a, **k):
            calls["node"] += 1
            return ep.web.Response(status=200, body=b'{"result":"FROM_NODE"}')

        p._forward_to_analytical = fake_offload
        p._try_servers = fake_try

        body = json.dumps(
            {
                "method": "eth_getLogs",
                "params": getlogs_params(toBlock=hex(HORIZON - 10)),
            }
        ).encode()
        resp = await p.proxy_handler(FakeRequest(body))
        check(
            "historical -> offloaded",
            calls == {"offload": 1, "node": 0}
            and resp.body == b'{"result":"FROM_ANALYTICAL"}',
        )

        # Tip-touching getLogs -> node path.
        calls.update(offload=0, node=0)
        body = json.dumps(
            {"method": "eth_getLogs", "params": getlogs_params(toBlock="latest")}
        ).encode()
        resp = await p.proxy_handler(FakeRequest(body))
        check(
            "tip -> node",
            calls == {"offload": 0, "node": 1}
            and resp.body == b'{"result":"FROM_NODE"}',
        )

        # Non-getLogs -> node path, never offload.
        calls.update(offload=0, node=0)
        body = json.dumps({"method": "eth_call", "params": []}).encode()
        await p.proxy_handler(FakeRequest(body))
        check("eth_call -> node", calls == {"offload": 0, "node": 1})

        # Backend fails (returns None) -> fall back to node.
        calls.update(offload=0, node=0)

        async def failing_offload(data, headers, rpc_params):
            calls["offload"] += 1

        p._forward_to_analytical = failing_offload
        body = json.dumps(
            {
                "method": "eth_getLogs",
                "params": getlogs_params(toBlock=hex(HORIZON - 10)),
            }
        ).encode()
        resp = await p.proxy_handler(FakeRequest(body))
        check(
            "offload fails -> node fallback",
            calls == {"offload": 1, "node": 1}
            and resp.body == b'{"result":"FROM_NODE"}',
        )

    asyncio.run(run())


if __name__ == "__main__":
    test_resolve()
    test_should_offload()
    test_dispatch()
    print("\n" + ("=" * 50))
    if failures:
        print(f"FAILED ({len(failures)}): {failures}")
        raise SystemExit(1)
    print("ALL OFFLOAD ROUTING TESTS PASSED")
