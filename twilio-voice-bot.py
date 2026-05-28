"""
TWILIO VOICE BOT - Python Version
Call -> Media Stream -> STT (Deepgram) -> process_user_input()
-> TTS Response spoken back into the call via Twilio

INSTALL:
    pip install twilio deepgram-sdk flask flask-sock requests python-dotenv

.env file:
    TWILIO_ACCOUNT_SID=ACxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
    TWILIO_AUTH_TOKEN=your_auth_token
    TWILIO_PHONE_NUMBER=+1xxxxxxxxxx
    DEEPGRAM_API_KEY=your_deepgram_key
    SERVER_URL=https://your-ngrok-or-server.com
    PORT=3000

USAGE:
    python twilio_voice_bot.py

Then set your Twilio phone number webhook to:
    https://your-server.com/incoming-call
"""

import os
import json
import base64
import asyncio
import threading
from urllib.parse import quote

from flask import Flask, request, Response
from flask_sock import Sock
from twilio.rest import Client as TwilioClient
from twilio.twiml.voice_response import VoiceResponse, Connect, Stream
from deepgram import (
    DeepgramClient,
    LiveTranscriptionEvents,
    LiveOptions,
)
from dotenv import load_dotenv

load_dotenv()

# ---- Config ------------------------------------------------------------------
TWILIO_ACCOUNT_SID  = os.getenv("TWILIO_ACCOUNT_SID")
TWILIO_AUTH_TOKEN   = os.getenv("TWILIO_AUTH_TOKEN")
TWILIO_PHONE_NUMBER = os.getenv("TWILIO_PHONE_NUMBER")
DEEPGRAM_API_KEY    = os.getenv("DEEPGRAM_API_KEY")
SERVER_URL          = os.getenv("SERVER_URL", "https://your-server.com").rstrip("/")
PORT                = int(os.getenv("PORT", 3000))

twilio_client = TwilioClient(TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN)
deepgram      = DeepgramClient(DEEPGRAM_API_KEY)

app  = Flask(__name__)
sock = Sock(app)

# callSid -> { "transcript": list, "is_processing": bool }
sessions = {}


# ==============================================================================
# 1. YOUR BUSINESS LOGIC FUNCTION
#    Replace this with your AI, database lookup, IVR logic, etc.
#    Must return a string that will be spoken back to the caller.
# ==============================================================================
async def process_user_input(transcript: str, call_sid: str) -> str:
    print(f"\n[{call_sid}] Processing: \"{transcript}\"")

    text = transcript.lower()

    if any(w in text for w in ["hello", "hi"]):
        return "Hello! How can I help you today?"

    if any(w in text for w in ["balance", "account"]):
        return "Your current account balance is five hundred dollars."

    if any(w in text for w in ["hours", "open"]):
        return "We are open Monday to Friday, 9 AM to 6 PM."

    if any(w in text for w in ["bye", "goodbye"]):
        return "Thank you for calling. Goodbye!"

    # -- Swap this block for OpenAI / Claude / your API -----------------------
    #
    # Example with Claude (Anthropic):
    #
    # import anthropic
    # client = anthropic.Anthropic()
    # message = client.messages.create(
    #     model="claude-sonnet-4-20250514",
    #     max_tokens=200,
    #     system="You are a helpful phone assistant. Keep responses short.",
    #     messages=[{"role": "user", "content": transcript}],
    # )
    # return message.content[0].text
    #
    # Example with OpenAI:
    #
    # from openai import OpenAI
    # client = OpenAI()
    # resp = client.chat.completions.create(
    #     model="gpt-4o",
    #     messages=[
    #         {"role": "system", "content": "You are a helpful phone assistant. Be brief."},
    #         {"role": "user",   "content": transcript},
    #     ],
    #     max_tokens=150,
    # )
    # return resp.choices[0].message.content
    # --------------------------------------------------------------------------

    return f"You said: {transcript}. How else can I help you?"


# ==============================================================================
# 2. INCOMING CALL WEBHOOK
#    Twilio hits this when someone calls your number.
#    Returns TwiML that opens a Media Stream WebSocket.
# ==============================================================================
@app.route("/incoming-call", methods=["POST"])
def incoming_call():
    call_sid = request.form.get("CallSid", "unknown")
    print(f"\nIncoming call: {call_sid}")

    ws_url = SERVER_URL.replace("https://", "wss://").replace("http://", "ws://")

    response = VoiceResponse()
    response.say(
        "Hello! I am your voice assistant. Please speak after the beep.",
        voice="Polly.Joanna"
    )

    connect = Connect()
    stream  = Stream(url=f"{ws_url}/audio-stream")
    stream.parameter(name="callSid", value=call_sid)
    connect.append(stream)
    response.append(connect)

    return Response(str(response), mimetype="text/xml")


# ==============================================================================
# 3. OUTBOUND CALL INITIATOR (optional)
#    POST /make-call   JSON body: { "to": "+1xxxxxxxxxx" }
# ==============================================================================
@app.route("/make-call", methods=["POST"])
def make_call():
    body = request.get_json() or {}
    to   = body.get("to")

    if not to:
        return {"error": "Missing 'to' phone number"}, 400

    try:
        call = twilio_client.calls.create(
            to=to,
            from_=TWILIO_PHONE_NUMBER,
            url=f"{SERVER_URL}/incoming-call",
        )
        print(f"\nOutbound call started: {call.sid} -> {to}")
        return {"success": True, "callSid": call.sid}
    except Exception as e:
        print(f"Failed to make call: {e}")
        return {"error": str(e)}, 500


# ==============================================================================
# 4. RESPOND BACK INTO THE CALL
#    After STT + processing, redirect the live call to TwiML that speaks
#    the AI response, then re-opens the Media Stream for the next round.
# ==============================================================================
def speak_response_in_call(call_sid: str, response_text: str):
    try:
        print(f"\n[{call_sid}] Speaking: \"{response_text}\"")
        encoded = quote(response_text)
        twilio_client.calls(call_sid).update(
            url=f"{SERVER_URL}/speak-response?text={encoded}&callSid={call_sid}",
            method="POST",
        )
    except Exception as e:
        print(f"Failed to speak response: {e}")


@app.route("/speak-response", methods=["POST"])
def speak_response():
    text     = request.args.get("text", "I did not catch that. Please try again.")
    call_sid = request.args.get("callSid", "")

    print(f"\n[{call_sid}] TwiML speak: \"{text}\"")

    ws_url = SERVER_URL.replace("https://", "wss://").replace("http://", "ws://")

    response = VoiceResponse()
    response.say(escape_xml(text), voice="Polly.Joanna")

    connect = Connect()
    stream  = Stream(url=f"{ws_url}/audio-stream")
    stream.parameter(name="callSid", value=call_sid)
    connect.append(stream)
    response.append(connect)

    return Response(str(response), mimetype="text/xml")


# ==============================================================================
# 5. WEBSOCKET - TWILIO MEDIA STREAM HANDLER
#    Receives raw mulaw 8kHz audio from Twilio in real time.
#    Pipes it to Deepgram for STT, then calls process_user_input().
# ==============================================================================
@sock.route("/audio-stream")
def audio_stream(ws):
    print("\nWebSocket connected (Twilio Media Stream)")

    call_sid      = None
    dg_conn       = None
    transcript    = []
    silence_timer = [None]
    is_processing = [False]

    loop = asyncio.new_event_loop()

    # -- Open Deepgram live STT ------------------------------------------------
    def open_deepgram():
        conn = deepgram.listen.live.v("1")

        def on_transcript(self_conn, result, **kwargs):
            alt   = result.channel.alternatives[0]
            chunk = alt.transcript.strip()
            if not chunk:
                return

            if result.is_final:
                transcript.append(chunk)
                print(f"Transcript so far: \"{' '.join(transcript)}\"")

                if silence_timer[0]:
                    silence_timer[0].cancel()
                silence_timer[0] = threading.Timer(1.5, flush_transcript)
                silence_timer[0].start()

        def on_utterance_end(self_conn, utt_end, **kwargs):
            print("Utterance end detected")
            if silence_timer[0]:
                silence_timer[0].cancel()
            flush_transcript()

        def on_error(self_conn, error, **kwargs):
            print(f"Deepgram error: {error}")

        def on_close(self_conn, close, **kwargs):
            print("Deepgram connection closed")

        conn.on(LiveTranscriptionEvents.Transcript,   on_transcript)
        conn.on(LiveTranscriptionEvents.UtteranceEnd, on_utterance_end)
        conn.on(LiveTranscriptionEvents.Error,        on_error)
        conn.on(LiveTranscriptionEvents.Close,        on_close)

        options = LiveOptions(
            model           = "nova-2",
            encoding        = "mulaw",    # Twilio native format - no conversion needed
            sample_rate     = 8000,
            channels        = 1,
            punctuate       = True,
            interim_results = True,
            utterance_end_ms= "1500",
            vad_events      = True,
        )
        conn.start(options)
        return conn

    # -- Flush transcript -> process -> speak ----------------------------------
    def flush_transcript():
        if not transcript or is_processing[0]:
            return

        full_text = " ".join(transcript).strip()
        transcript.clear()

        if not full_text:
            return

        is_processing[0] = True

        def run():
            try:
                result = loop.run_until_complete(
                    process_user_input(full_text, call_sid)
                )
                if result and call_sid:
                    speak_response_in_call(call_sid, result)
            except Exception as e:
                print(f"process_user_input error: {e}")
            finally:
                is_processing[0] = False

        threading.Thread(target=run, daemon=True).start()

    # -- WebSocket message loop ------------------------------------------------
    try:
        while True:
            raw = ws.receive()
            if raw is None:
                break

            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                continue

            event = data.get("event")

            if event == "start":
                params   = data.get("start", {})
                call_sid = (
                    params.get("customParameters", {}).get("callSid")
                    or params.get("callSid")
                )
                print(f"\nStream started - callSid: {call_sid}")
                dg_conn = open_deepgram()
                sessions[call_sid] = {"ws": ws}

            elif event == "media":
                if dg_conn is None or is_processing[0]:
                    continue
                payload     = data["media"]["payload"]
                audio_bytes = base64.b64decode(payload)
                dg_conn.send(audio_bytes)

            elif event == "stop":
                print(f"\nStream stopped - callSid: {call_sid}")
                if silence_timer[0]:
                    silence_timer[0].cancel()
                if dg_conn:
                    dg_conn.finish()
                if call_sid and call_sid in sessions:
                    del sessions[call_sid]
                break

    except Exception as e:
        print(f"WebSocket error: {e}")
    finally:
        if silence_timer[0]:
            silence_timer[0].cancel()
        if dg_conn:
            try:
                dg_conn.finish()
            except Exception:
                pass
        if call_sid and call_sid in sessions:
            del sessions[call_sid]
        loop.close()
        print("WebSocket disconnected")


# ==============================================================================
# 6. HELPERS
# ==============================================================================
def escape_xml(text: str) -> str:
    return (
        text
        .replace("&",  "&amp;")
        .replace("<",  "&lt;")
        .replace(">",  "&gt;")
        .replace('"',  "&quot;")
        .replace("'",  "&apos;")
    )


@app.route("/health")
def health():
    return {"status": "ok", "active_sessions": len(sessions)}


# ==============================================================================
# 7. START SERVER
# ==============================================================================
if __name__ == "__main__":
    print(f"Twilio Voice Bot running on port {PORT}")
    print(f"Webhook URL : {SERVER_URL}/incoming-call")
    print(f"WebSocket   : {SERVER_URL.replace('https://', 'wss://')}/audio-stream")
    app.run(host="0.0.0.0", port=PORT, debug=False)