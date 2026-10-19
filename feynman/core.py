#!/usr/bin/env python3
"""
FEYNMAN core daemon — the always-on resident.

One process on the laptop holding: brain + 19 tools + confirmation gate +
memory logging + the Google Live connection. Remote clients (phone app,
desk frontends) connect over websocket (Tailscale) and stream audio; the
core relays to Google and back. All intelligence stays here.

Protocol (client <-> daemon, JSON per frame):
  client -> daemon:
    {"type":"auth","token":...}          first message, required
    {"type":"begin"}                     request conversation (busy -> refused)
    {"type":"audio","data":"<b64 pcm16k>"}  mic audio (relayed to Live API)
    {"type":"text","text":"..."}         typing fallback
    {"type":"end"}                       close the conversation politely
  daemon -> client:
    {"type":"session","state":"active"|"busy"|"ended"}
    {"type":"audio","data":"<b64 pcm24k>"}
    {"type":"transcript","role":"user|assistant","text":...}
    {"type":"tool","name":...,"state":"gated"|"executed","args":...,"result":...}
    {"type":"status","text":...}         interrupted / errors / notices

Sleep model: no conversation -> no Google connection at all. A conversation
ends after FEYNMAN_IDLE_TIMEOUT seconds without audio. The brain persists
across everything.
"""
import asyncio, base64, json, os, subprocess, sys, time

import websockets

try:
    from . import config, tools as FT
    from .brain.memory import Brain
    from .live import OPERATOR_CONTEXT, CONFIRM_TOOLS, GATE_MSG, APPROVAL_WINDOW
    from . import playbooks as PB
except ImportError:
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from feynman import config, tools as FT
    from feynman.brain.memory import Brain
    from feynman.live import OPERATOR_CONTEXT, CONFIRM_TOOLS, GATE_MSG, APPROVAL_WINDOW

BRAIN = Brain()
TOKEN_PATH = os.path.join(config.DATA_DIR, "remote.token")
PORT = int(os.environ.get("FEYNMAN_PORT", "8787"))
IDLE_TIMEOUT = int(os.environ.get("FEYNMAN_IDLE_TIMEOUT", "90"))

_approved = {}          # gate state (same semantics as live.py)


def vertex_token():
    return subprocess.run(["gcloud", "auth", "print-access-token"],
                          capture_output=True, text=True).stdout.strip()


def setup_message():
    return {"setup": {
        "model": (f"projects/{config.GCP_PROJECT}/locations/{config.GCP_REGION}"
                  f"/publishers/google/models/{config.MODEL}"),
        "generation_config": {
            "response_modalities": ["AUDIO"],
            "speech_config": {"voice_config": {
                "prebuilt_voice_config": {"voice_name": config.VOICE}}},
        },
        "system_instruction": {"parts": [{
            "text": (OPERATOR_CONTEXT
                     + f"\n\nMODEL IDENTITY: You are Feynman. Your underlying "
                       f"model is {config.MODEL} on Dinesh's GCP project — when "
                       f"asked which model you are, state exactly this; never "
                       f"guess your version from memory."
                     + "\n\n---\n\n" + PB.index_block()
                     + "\n\n---\n\n" + BRAIN.build_system_prompt())}]},
        "realtime_input_config": {"automatic_activity_detection": {
            "silence_duration_ms": int(os.environ.get("FEYNMAN_SILENCE_MS", "1100")),
            "prefix_padding_ms": 800,
            "end_of_speech_sensitivity": "END_SENSITIVITY_LOW",
            "start_of_speech_sensitivity": "START_SENSITIVITY_LOW",
        }},
        "input_audio_transcription": {},
        "output_audio_transcription": {},
        "tools": FT.declarations(),
    }}


class Conversation:
    """One active client-owned conversation with the Live API."""

    def __init__(self, client_ws, owner_id):
        self.client = client_ws
        self.owner = owner_id
        self.live = None
        self.last_activity = time.time()
        self.in_buf, self.out_buf = [], []
        self.closed = False
        self._tasks = []

    async def send(self, obj):
        try:
            await self.client.send(json.dumps(obj))
        except Exception:
            pass

    # ------------------------------------------------ lifecycle
    async def start(self):
        BRAIN.log("meta", "session_start")
        self.live = await websockets.connect(
            config.LIVE_URL,
            additional_headers={"Authorization": "Bearer " + vertex_token()},
            open_timeout=20, max_size=2**22)
        await self.live.send(json.dumps(setup_message()))
        self._tasks.append(asyncio.create_task(self._live_receiver()))
        self._tasks.append(asyncio.create_task(self._idle_watchdog()))
        await self.send({"type": "session", "state": "active"})

    async def close(self, reason="ended"):
        if self.closed:
            return
        self.closed = True
        self._flush("user"); self._flush("assistant")
        BRAIN.log("meta", "session_end")
        for t in self._tasks:
            t.cancel()
        if self.live:
            await self.live.close()
        await self.send({"type": "session", "state": "ended", "reason": reason})

    async def _idle_watchdog(self):
        while not self.closed:
            await asyncio.sleep(5)
            if time.time() - self.last_activity > IDLE_TIMEOUT:
                await self.close(reason="idle")
                return

    # ------------------------------------------------ client input
    async def feed_audio(self, b64_pcm):
        self.last_activity = time.time()
        if self.live and not self.closed:
            await self.live.send(json.dumps({"realtime_input": {"media_chunks": [{
                "mime_type": f"audio/pcm;rate=16000", "data": b64_pcm}]}}))

    async def send_text(self, text):
        self.last_activity = time.time()
        if self.live and not self.closed:
            await self.live.send(json.dumps({"client_content": {
                "turns": [{"role": "user", "parts": [{"text": text}]}],
                "turn_complete": True}}))

    # ------------------------------------------------ live output
    async def _live_receiver(self):
        try:
            async for raw in self.live:
                if self.closed:
                    return
                msg = json.loads(raw)
                sc = msg.get("serverContent", {})

                if msg.get("setupComplete"):
                    await self.send({"type": "status", "text": "ready"})

                elif sc.get("interrupted"):
                    self.out_buf.clear()
                    await self.send({"type": "status", "text": "interrupted"})

                elif sc.get("modelTurn", {}).get("parts"):
                    for part in sc["modelTurn"]["parts"]:
                        inline = part.get("inlineData")
                        if inline:
                            self.last_activity = time.time()
                            await self.send({"type": "audio", "data": inline["data"]})

                elif sc.get("inputTranscription", {}).get("text"):
                    t = sc["inputTranscription"]
                    await self.send({"type": "transcript", "role": "user",
                                     "final": bool(t.get("finished")),
                                     "text": t["text"]})
                    self.in_buf.append(t["text"])
                    if t.get("finished"):
                        self._flush("user")

                elif sc.get("outputTranscription", {}).get("text"):
                    t = sc["outputTranscription"]
                    await self.send({"type": "transcript", "role": "assistant",
                                     "final": bool(t.get("finished")),
                                     "text": t["text"]})
                    self.out_buf.append(t["text"])
                    if t.get("finished"):
                        self._flush("assistant")

                elif sc.get("turnComplete"):
                    self._flush("user"); self._flush("assistant")

                if msg.get("toolCall", {}).get("functionCalls"):
                    for fc in msg["toolCall"]["functionCalls"]:
                        await self._run_tool(fc)

                if msg.get("error"):
                    await self.send({"type": "error",
                                     "text": json.dumps(msg["error"])[:300]})
        except (websockets.exceptions.ConnectionClosed, asyncio.CancelledError):
            pass
        finally:
            if not self.closed:
                await self.close(reason="live-closed")

    def _flush(self, role):
        buf = self.in_buf if role == "user" else self.out_buf
        if buf:
            text = "".join(buf).strip()
            buf.clear()
            if text:
                BRAIN.log(role, text)
                if role == "user":
                    self._gate_verdict(text)

    def _gate_verdict(self, text):
        """The user's first utterance after a gate is the spoken verdict."""
        if _approved.get("__pending__"):
            low = text.lower()
            veto = any(w in low for w in ("no", "don't", "dont", "stop",
                                          "wait", "cancel", "not yet"))
            _approved.pop("__pending__", None)
            tool = _approved.pop("__tool__", None)
            if tool and not veto:
                _approved[tool] = time.time() + APPROVAL_WINDOW

    async def _run_tool(self, fc):
        name, args = fc.get("name"), fc.get("args") or {}
        await self.send({"type": "tool", "name": name, "state": "called",
                         "args": args})

        if name in CONFIRM_TOOLS:
            if time.time() < _approved.get(name, 0):
                _approved.pop(name, None)          # single-use approval
            else:
                _approved["__pending__"] = True
                _approved["__tool__"] = name
                BRAIN.log("tool", f"[gate] {name} held: {json.dumps(args)[:300]}")
                await self.send({"type": "tool", "name": name,
                                 "state": "gated", "args": args})
                await self.live.send(json.dumps(
                    {"tool_response": {"functionResponses": [{
                        "id": fc.get("id"), "name": name,
                        "response": {"result": GATE_MSG}}]}}))
                return

        try:
            result = await asyncio.to_thread(FT.dispatch, name, args)
        except Exception as e:
            result = f"tool crashed: {e}"
        BRAIN.log("tool", f"[call] {name} {json.dumps(args)[:300]} -> {str(result)[:200]}")
        await self.send({"type": "tool", "name": name, "state": "executed",
                         "result": str(result)[:500]})
        await self.live.send(json.dumps(
            {"tool_response": {"functionResponses": [{
                "id": fc.get("id"), "name": name,
                "response": {"result": str(result)[:8000]}}]}}))


# ================================================================ server
CONV: Conversation | None = None

async def handler(ws):
    global CONV
    owner = id(ws)
    authed = False
    if os.path.exists(TOKEN_PATH):
        expected = open(TOKEN_PATH).read().strip()
    else:
        expected = ""
    try:
        raw = await asyncio.wait_for(ws.recv(), timeout=10)
        m = json.loads(raw)
        if not expected or m.get("type") != "auth" or m.get("token") != expected:
            await ws.send(json.dumps({"type": "error", "text": "auth failed"}))
            return
        authed = True
        print(f"[core] client authenticated {ws.remote_address}", flush=True)
        await ws.send(json.dumps({"type": "status", "text": "connected to feynman"}))

        async for raw in ws:
            m = json.loads(raw)
            t = m.get("type")

            if t == "ping":
                await ws.send(json.dumps({"type": "pong"}))

            elif t == "begin":
                print(f"[core] begin requested {ws.remote_address}", flush=True)
                if CONV and not CONV.closed:
                    await ws.send(json.dumps({"type": "session", "state": "busy"}))
                    continue
                CONV = Conversation(ws, owner)
                try:
                    await CONV.start()
                except Exception as e:
                    await ws.send(json.dumps({"type": "error",
                                              "text": f"live connect failed: {e}"}))
                    await CONV.close(reason="failed")
                    CONV = None

            elif t == "audio":
                if CONV and not CONV.closed and CONV.owner == owner:
                    await CONV.feed_audio(m.get("data", ""))

            elif t == "text":
                if CONV and not CONV.closed and CONV.owner == owner:
                    await CONV.send_text(m.get("text", ""))

            elif t == "end":
                if CONV and CONV.owner == owner:
                    await CONV.close(reason="client-ended")
                    CONV = None

    except (websockets.exceptions.ConnectionClosed, asyncio.TimeoutError):
        pass
    finally:
        if CONV and CONV.owner == owner and authed:
            await CONV.close(reason="client-dropped")
            CONV = None


async def main():
    if not config.GCP_PROJECT:
        print("[feynman] FEYNMAN_GCP_PROJECT not set — refusing to start")
        return
    print(f"[feynman] core daemon on 0.0.0.0:{PORT} "
          f"(auth {'on' if os.path.exists(TOKEN_PATH) else 'OPEN — no token file!'})")
    print(f"[feynman] tailnet address: connect phone to ws://<laptop-ip>:{PORT}")
    async with websockets.serve(handler, "0.0.0.0", PORT, max_size=2**22):
        await asyncio.Future()          # run forever


if __name__ == "__main__":
    asyncio.run(main())
