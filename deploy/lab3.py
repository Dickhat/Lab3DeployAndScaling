#!/usr/bin/env python3
"""Run the two-instance lab deployment, switch versions, and verify failover."""

import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import ssl
import subprocess
import tempfile
import time
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parent
UPSTREAM = ROOT / "nginx" / "active-upstream.conf"
NGINX_CONFIG = "/etc/nginx/lab3/nginx.conf"

def compose(*args, env=None):
    subprocess.run(["docker", "compose", *args], cwd=ROOT, env=env, check=True)

@contextmanager
def deployment_lock():
    with (ROOT / ".lab3.lock").open("a+b") as lock:
        if os.name == "nt":
            import msvcrt

            lock.seek(0)
            acquire = lambda: msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            acquire = lambda: fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            acquire()
        except OSError as error:
            raise RuntimeError("Another deployment command is already running") from error
        yield

def services(colour):
    return tuple(f"tasks-{colour}-{index}" for index in (1, 2))

def active_colour():
    if not UPSTREAM.exists():
        return "blue"
    
    match = re.search(r"server tasks-(blue|green)-1:8000", UPSTREAM.read_text(encoding="ascii"))
    
    if not match:
        raise RuntimeError(f"Cannot determine the active colour in {UPSTREAM}")
    return match[1]

def select_upstream(colour):
    first, second = services(colour)
    content = f"""upstream active_tasks {{
    zone tasks_{colour} 64k;
    resolver 127.0.0.11 valid=1s ipv6=off;
    resolver_timeout 1s;
    server {first}:8000 resolve max_fails=1 fail_timeout=2s;
    server {second}:8000 resolve max_fails=1 fail_timeout=2s;
    keepalive 16;
}}
"""
    if UPSTREAM.exists() and UPSTREAM.read_text(encoding="ascii") == content:
        return False
    with tempfile.NamedTemporaryFile(mode="w", encoding="ascii", dir=UPSTREAM.parent,
                                     prefix=".upstream-", delete=False) as pending:
        pending.write(content)
    try:
        os.replace(pending.name, UPSTREAM)
    finally:
        Path(pending.name).unlink(missing_ok=True)
    return True

def health():
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    tls.load_verify_locations(cafile=str(ROOT / "certs" / "fullchain.pem"))
    
    with urlopen("https://127.0.0.1:8443/healthz", context=tls, timeout=3) as reply:
        result = json.load(reply)
    
    if result.get("status") != "ok":
        raise RuntimeError(f"Unexpected health response: {result}")
    return result

def wait_for_traffic(colour, release=None, require_both=True):
    instances = set()
    expected = {f"{colour}-1", f"{colour}-2"}
    deadline = time.monotonic() + 20
    
    while time.monotonic() < deadline:
        try:
            result = health()
            if result.get("instance") in expected and (release is None or result.get("release") == release):
                instances.add(result["instance"])
                if not require_both or instances == expected:
                    print(f"Serving {result['release']} through nginx on {', '.join(sorted(instances))}", flush=True)
                    return
        except OSError:
            pass
        time.sleep(0.2)
    raise RuntimeError(f"nginx did not reach the expected {colour} instances ({', '.join(sorted(instances)) or 'none'})")

def start_pair(colour, build=False, release=None):
    pair = services(colour)
    if build:
        env = os.environ.copy()
        if release:
            env[f"TASKS_{colour.upper()}_RELEASE"] = release
        compose("build", pair[0], env=env)
    compose("up", "-d", "--wait", "--wait-timeout", "90", "--no-deps", "--no-build", *pair)

def reload_nginx():
    compose("exec", "-T", "nginx", "nginx", "-c", NGINX_CONFIG, "-t")
    compose("exec", "-T", "nginx", "nginx", "-c", NGINX_CONFIG, "-s", "reload")

def start(args):
    colour = active_colour()
    start_pair(colour, args.build)
    
    changed = select_upstream(colour)
    compose("up", "-d", "--no-deps", "nginx")
    
    if changed:
        reload_nginx()
    
    wait_for_traffic(colour)

def switch(args):
    previous = active_colour()
    if args.colour == previous:
        raise RuntimeError(f"{previous} already serves traffic")
    
    wait_for_traffic(previous, require_both=False)
    
    try:
        start_pair(args.colour, not args.reuse_image, args.release)
    except subprocess.CalledProcessError:
        compose("stop", *services(args.colour))
        raise
    
    try:
        select_upstream(args.colour)
        reload_nginx()
        wait_for_traffic(args.colour, args.release)
    except (RuntimeError, OSError, subprocess.SubprocessError):
        select_upstream(previous)
        reload_nginx()
        compose("stop", *services(args.colour))
        raise

    time.sleep(5)
    compose("stop", *services(previous))

def failover(args):
    colour = active_colour()
    if args.colour and args.colour != colour:
        raise RuntimeError(f"The active colour is {colour}")
    wait_for_traffic(colour)
    failed, _ = services(colour)
    try:
        compose("stop", failed)
        for _ in range(6):
            result = health()
            if result.get("instance") != f"{colour}-2":
                raise RuntimeError(f"Unexpected failover response: {result}")
            print(json.dumps(result), flush=True)
            time.sleep(1)
    finally:
        compose("start", failed)
        wait_for_traffic(colour)

def stop(_args):
    compose("--profile", "*", "stop")

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    start_command = commands.add_parser("start")
    start_command.add_argument("--build", action="store_true")
    start_command.set_defaults(run=start)

    switch_command = commands.add_parser("switch")
    switch_command.add_argument("colour", choices=("blue", "green"))

    version = switch_command.add_mutually_exclusive_group(required=True)
    version.add_argument("--release")
    version.add_argument("--reuse-image", action="store_true")

    switch_command.set_defaults(run=switch)

    failover_command = commands.add_parser("failover")
    failover_command.add_argument("colour", nargs="?", choices=("blue", "green"))
    failover_command.set_defaults(run=failover)

    commands.add_parser("stop").set_defaults(run=stop)
    args = parser.parse_args()

    if getattr(args, "release", None) is not None and not re.fullmatch(r"\d+\.\d+\.\d+", args.release):
        parser.error("--release must use the X.Y.Z format")
    try:
        with deployment_lock():
            args.run(args)
    except (RuntimeError, OSError, subprocess.SubprocessError) as error:
        parser.exit(1, f"{error}\n")

if __name__ == "__main__":
    main()
