#!/usr/bin/env python3
"""Daemon protocol E2E — a fake phone client talks to the core daemon.

Spins up feynman.core on a test port with an isolated FEYNMAN_DATA,
connects a websocket client (like the app would), and drives a full
conversation round: auth -> begin -> typed request that forces a tool
call -> tool executes on the laptop -> turn completes.

Run:  python3 tests/test_daemon.py
"""
import asyncio, json, os, subprocess, sys, tempfile, time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

PASS, FAIL = [], []

def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"{'✅' if cond else '❌'} {name}" + (f"  — {detail}" if detail and not cond else ""))


async def drive(port, token, journal):
    import websockets
    events = []
    async with websockets.connect(f"ws://127.0.0.1:{port}", max_size=2**22) as ws:
        await ws.send(json.dumps({"type": "auth", "token": "wrong-token"}))
        r = json.loads(await asyncio.wait_for(ws.recv(), 10))
        check("auth: wrong token rejected", r.get("type") == "error")
    async with websockets.connect(f"ws://127.0.0.1:{port}", max_size=2**22) as ws:
        await ws.send(json.dumps({"type": "auth", "token": token}))
        r = json.loads(await asyncio.wait_for(ws.recv(), 10))
        check("auth: accepted", r.get("type") == "status")

        await ws.send(json.dumps({"type": "begin"}))
        state = None
        for _ in range(20):
            r = json.loads(await asyncio.wait_for(ws.recv(), 30))
            events.append(r)
            if r.get("type") == "session":
                state = r.get("state"); break
        check("conversation began", state == "active", str(events[-1]))

        # second client while busy -> refused politely
        async with websockets.connect(f"ws://127.0.0.1:{port}") as ws2:
            await ws2.send(json.dumps({"type": "auth", "token": token}))
            await asyncio.wait_for(ws2.recv(), 10)
            await ws2.send(json.dumps({"type": "begin"}))
            r2 = json.loads(await asyncio.wait_for(ws2.recv(), 30))
            check("busy policy: second conversation refused",
                  r2.get("type") == "session" and r2.get("state") == "busy")

        # drive a tool round through the daemon (journal is ungated)
        await ws.send(json.dumps({"type": "text",
            "text": "Call the journal tool right now with the text "
                    "'daemon e2e ok' and then say DONE."}))

        tool_events, done = [], False
        deadline = time.time() + 180
        speak_deadline = 0    # set once the tool executes: wait 25s of speaking
        while time.time() < deadline and not done:
            try:
                r = json.loads(await asyncio.wait_for(ws.recv(), 90))
            except asyncio.TimeoutError:
                break
            events.append(r)
            if r.get("type") == "tool":
                tool_events.append(r)
                if r.get("state") == "executed":
                    speak_deadline = time.time() + 25
            if r.get("type") == "session" and r.get("state") == "ended":
                break
            # wait long enough for the turn to complete
            if any(t.get("state") == "executed" and t.get("name") == "journal"
                   for t in tool_events) and time.time() > speak_deadline:
                await ws.send(json.dumps({"type": "end"}))

        check("tool event relayed to client",
              any(t.get("name") == "journal" for t in tool_events),
              str(tool_events)[:200])
        check("tool executed on laptop (journaled)",
              "daemon e2e ok" in open(journal).read())
        transcript_roles = {e.get("role") for e in events
                            if e.get("type") == "transcript"}
        check("captions relayed", "assistant" in transcript_roles,
              str(list(transcript_roles)) + " (user captions need voice input)")

    return events


def main():
    tmp = tempfile.mkdtemp(prefix="feynman-daemon-test-")
    os.makedirs(f"{tmp}/brain/out", exist_ok=True)
    env = dict(os.environ)
    env.update({
        "FEYNMAN_DATA": tmp,
        "FEYNMAN_GCP_PROJECT": os.environ.get("FEYNMAN_GCP_PROJECT", ""),
        "FEYNMAN_PORT": "8791",
        "FEYNMAN_IDLE_TIMEOUT": "300",          # don't idle out mid-test
    })
    if not env["FEYNMAN_GCP_PROJECT"]:
        print("set FEYNMAN_GCP_PROJECT first"); sys.exit(2)

    import secrets
    tok = secrets.token_hex(16)
    open(f"{tmp}/remote.token", "w").write(tok)

    # copy dossiers so the system prompt is realistic
    import shutil
    shutil.copytree(f"{ROOT}/feynman/brain/dossiers_example", f"{tmp}/brain/dossiers",
                    dirs_exist_ok=True)

    proc = subprocess.Popen([sys.executable, "-m", "feynman.core"], cwd=ROOT,
                            env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True)
    try:
        time.sleep(6)          # boot + brain load
        asyncio.run(drive(8791, tok, f"{tmp}/brain/out/journal.md"))
    finally:
        proc.terminate()
        out = proc.stdout.read() if proc.stdout else ""
        print("\n--- daemon log tail ---")
        print("\n".join(out.splitlines()[-8:]))

    print(f"\n{'='*44}\nPASS {len(PASS)}  FAIL {len(FAIL)}")
    if FAIL:
        print("FAILED:", *FAIL, sep="\n  - "); sys.exit(1)
    print("DAEMON PROTOCOL GREEN ✅")


if __name__ == "__main__":
    main()
