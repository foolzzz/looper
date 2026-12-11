"""Standalone process-table probe: emits one JSON line of counts, booleans and fixed vocabulary words."""
from __future__ import annotations

import ctypes
import hashlib
import json
import os
import struct
import subprocess
import sys
from pathlib import Path

KEY_ENV, KEY_MARKER, TOKEN_PREFIX, FD_MARKER, UNSUPPORTED = (
    b"DEEPSEEK_API_KEY", b"synthetic-offline-key", b"sdkgw_", b"LOOPER_GATEWAY_FD=", -1,
)
VOCABULARY = frozenset({
    "status", "platform", "has_hits", "key_hits", "token_hits", "fd_hits",
    "unreadable_chain", "unreadable_other", "chain_visibility", "kinship", "synthetic",
    "ok", "probe_error", "darwin", "linux", "other", "unsupported", "read_failed", "verified_zero",
    "gateway", "descendant", "unrelated", "unknown", "yes", "no",
})

def _valid(obj) -> bool:
    return (type(obj) is int or (type(obj) is str and obj in VOCABULARY)
            or (type(obj) is dict and all(type(k) is str and k in VOCABULARY and _valid(v) for k, v in obj.items())))

def _has_key_hash(environment: bytes, key_hash: bytes) -> bool:
    return any(
        hashlib.sha256(v).digest() == key_hash
        for e in environment.split(b"\0")
        for _, s, v in (e.partition(b"="),)
        if s
    )


def _row_has_key_hash(row: bytes, key_hash: bytes) -> bool:
    return any(
        hashlib.sha256(v).digest() == key_hash
        for tok in row.split()
        for _, s, v in (tok.partition(b"="),)
        if s
    )


def _match_env(environment: bytes, key_hash: bytes, *, strict_key: bool = False) -> list[bool]:
    matches: list[bool] = []
    for e in environment.split(b"\0"):
        n, s, v = e.partition(b"=")
        if not s:
            continue
        is_key = hashlib.sha256(v).digest() == key_hash
        if is_key or TOKEN_PREFIX in e or (not strict_key and (n == KEY_ENV or KEY_MARKER in e)):
            matches.append(is_key)
    return matches

def _parents(pid: int, parents: dict[int, int]) -> list[int]:
    chain: list[int] = []
    while pid > 0 and pid not in chain:
        chain.append(pid)
        pid = parents.get(pid, 0)
    return chain

def _linux_probe(key_hash: bytes, shell_pid: int, root: Path, *, strict_key: bool = False):
    parents, user_procs, counts, unreadable, candidates = {}, [], [0, 0, 0, 0], 0, {}
    uid = str(os.geteuid()).encode()
    for d in sorted(root.glob("[0-9]*")):
        try:
            st = dict(line.split(b":", 1) for line in (d / "status").read_bytes().splitlines() if b":" in line)
            parents[int(d.name)] = int(st[b"PPid"])
        except (OSError, KeyError, ValueError):
            continue
        if st.get(b"Uid", b"").split()[:1] == [uid]:
            user_procs.append((int(d.name), d))
    ancestors = set(_parents(shell_pid, parents))
    for pid, d in user_procs:
        try:
            env = (d / "environ").read_bytes()
        except OSError:
            if (d / "status").exists():
                unreadable, counts[3] = unreadable + 1, counts[3] + (pid in ancestors)
            continue
        scanned = env.replace(b"\0", b"\n")
        key_hit = _has_key_hash(env, key_hash) or (not strict_key and KEY_MARKER in scanned)
        token_hit = TOKEN_PREFIX in scanned
        fd_hit = FD_MARKER in scanned
        counts[0] += key_hit
        counts[1] += token_hit
        counts[2] += fd_hit
        if key_hit or token_hit or (not strict_key and KEY_ENV + b"=" in scanned):
            candidates[pid] = env
    hits = ({pid: m for pid, env in candidates.items() if (m := _match_env(env, key_hash, strict_key=strict_key))}
            if any(counts[:2]) else {})
    return counts, unreadable, parents, hits

def _darwin_environ(libc, pid: int) -> bytes | None:
    mib, size = (ctypes.c_int * 3)(1, 49, pid), ctypes.c_size_t()
    if libc.sysctl(mib, 3, None, ctypes.byref(size), None, 0) or size.value < 4:
        return None
    data = ctypes.create_string_buffer(size.value)
    if libc.sysctl(mib, 3, data, ctypes.byref(size), None, 0) or size.value < 4:
        return None
    argc, = struct.unpack_from("=i", data)
    return b"\0".join(data.raw[4:size.value].partition(b"\0")[2].lstrip(b"\0").split(b"\0", argc)[argc:])

def _ps(*args: str) -> list[bytes]:
    return subprocess.check_output(("/bin/ps", *args), env={"LC_ALL": "C"}, stderr=subprocess.DEVNULL).split(b"\n")

def _darwin_probe(key_hash: bytes, shell_pid: int, gateway: int, *, strict_key: bool = False):
    env_rows = _ps("-E", "-ww", "-x", "-o", "pid=", "-o", "command=")
    counts = [
        sum(_row_has_key_hash(r, key_hash) or (not strict_key and KEY_MARKER in r) for r in env_rows),
        sum(TOKEN_PREFIX in r for r in env_rows),
        sum(FD_MARKER in r for r in env_rows),
        UNSUPPORTED,
    ]
    parents = {int(f[0]): int(f[1]) for r in _ps("-ww", "-x", "-o", "pid=", "-o", "ppid=")
               if len(f := r.split()) >= 2 and f[0].isdigit() and f[1].isdigit()}
    libc, envs, hits, unreadable, chain = ctypes.CDLL(None), {}, {}, 0, _parents(shell_pid, parents)
    if gateway in chain and gateway in parents:
        envs = {pid: _darwin_environ(libc, pid) for pid in chain[:chain.index(gateway) + 1]}
        counts[3] = unreadable = sum(v is None for v in envs.values())
    if any(counts[:2]):
        for pid in parents:
            env = envs[pid] if pid in envs else _darwin_environ(libc, pid)
            if env is not None and (m := _match_env(env, key_hash, strict_key=strict_key)):
                hits[pid] = m
    return counts, unreadable, parents, hits

def _run(argv: list[str]) -> dict:
    opts = dict(zip(argv[0::2], argv[1::2], strict=True))
    if not set(opts).issubset({"--gateway-pid", "--shell-pid", "--proc-root", "--key-sha256"}):
        raise ValueError("unknown option")
    gateway, shell_pid, proc_root = int(opts["--gateway-pid"]), int(opts["--shell-pid"]), opts.get("--proc-root")
    raw_hash = opts.get("--key-sha256")
    if raw_hash is not None:
        key_hash = bytes.fromhex(raw_hash)
        if len(key_hash) != 32:
            raise ValueError("invalid key digest")
        strict_key = True
    else:
        key_hash = hashlib.sha256(KEY_MARKER).digest()
        strict_key = False
    plat = "linux" if proc_root else ("darwin" if sys.platform == "darwin" else "linux" if sys.platform.startswith("linux") else "other")
    counts, unreadable, parents, hits = (
        _linux_probe(key_hash, shell_pid, Path(proc_root or "/proc"), strict_key=strict_key)
        if (proc_root or plat != "darwin") else _darwin_probe(key_hash, shell_pid, gateway, strict_key=strict_key)
    )
    has_hits = any(counts[:2])
    kinship, synthetic = {"gateway": 0, "descendant": 0, "unrelated": 0, "unknown": 0}, {"yes": 0, "no": 0}
    for pid, matched in (hits.items() if has_hits else ()):
        chain = _parents(pid, parents)
        kind = ("gateway" if pid == gateway else "descendant" if gateway in chain
                else "unrelated" if chain and parents.get(chain[-1]) == 0 else "unknown")
        yes = sum(matched)
        kinship[kind], synthetic["yes"], synthetic["no"] = kinship[kind] + len(matched), synthetic["yes"] + yes, synthetic["no"] + len(matched) - yes
    vis = "unsupported" if counts[3] == UNSUPPORTED else ("read_failed" if counts[3] > 0 else "verified_zero")
    other_u = max(0, unreadable - max(counts[3], 0)) if (has_hits or (plat != "darwin" and counts[3] > 0)) else 0
    return {"status": "ok", "platform": plat, "has_hits": "yes" if has_hits else "no",
            "key_hits": counts[0], "token_hits": counts[1],
            "fd_hits": counts[2], "unreadable_chain": counts[3], "unreadable_other": other_u,
            "chain_visibility": vis, "kinship": kinship, "synthetic": synthetic}

def main(argv: list[str] | None = None) -> int:
    try:
        payload = _run(sys.argv[1:] if argv is None else argv)
        if not _valid(payload):
            raise ValueError("invalid payload")
        print(json.dumps(payload), flush=True)
        return 0
    except BaseException:
        try:
            print(json.dumps({"status": "probe_error"}), flush=True)
        except BaseException:
            pass
        return 1

if __name__ == "__main__":
    raise SystemExit(main())
