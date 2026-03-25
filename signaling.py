import modal
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
import uuid
from typing import List, Optional
import os
import requests

# 1. Initialize the Modal App and specify the image dependencies
image = modal.Image.debian_slim().pip_install(
    "fastapi[standard]", "pydantic", "requests"
)
app = modal.App("p2p-signaling-server")

# 2. Create a persistent Dict to share state across serverless containers
# This acts as our database. Data will automatically expire if we want,
# but by default it persists safely across cold starts.
signaling_db = modal.Dict.from_name("webrtc-signaling-db", create_if_missing=True)

# 3. Initialize FastAPI
web_app = FastAPI(title="Serverless P2P Signaling API")

# Configure CORS so your frontend can call this API from any domain
web_app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# --- Pydantic Models ---
class SessionDescription(BaseModel):
    type: str
    sdp: str


class ICECandidate(BaseModel):
    candidate: str
    sdpMid: Optional[str] = None
    sdpMLineIndex: Optional[int] = None


# --- API Routes ---


@web_app.post("/rooms")
def create_room():
    """Generates a new Room ID for peers to join."""
    room_id = str(uuid.uuid4())[:8]  # Short UUID for easy sharing
    return {"room_id": room_id}


@web_app.get("/turn-config")
def get_turn_config():
    """
    Returns the STUN/TURN configuration for the frontend WebRTC client.
    Fetches short-lived TURN credentials from the Cloudflare API.
    """
    api_token = os.environ.get("CLOUDFLARE_API_TOKEN")
    turn_key_id = os.environ.get("CLOUDFLARE_TURN_KEY_ID")

    # Fallback to free STUN if credentials are not configured or fail
    fallback_config = {"iceServers": [{"urls": "stun:stun.cloudflare.com:3478"}]}

    if not api_token or not turn_key_id:
        print("Warning: Cloudflare credentials not set. Falling back to STUN only.")
        return fallback_config

    url = f"https://rtc.live.cloudflare.com/v1/turn/keys/{turn_key_id}/credentials/generate-ice-servers"
    headers = {
        "Authorization": f"Bearer {api_token}",
        "Content-Type": "application/json",
    }
    payload = {"ttl": 86400}  # Set Time-To-Live to 24 hours

    try:
        response = requests.post(url, headers=headers, json=payload)
        response.raise_for_status()
        # The Cloudflare API conveniently returns the exact JSON structure WebRTC expects!
        return response.json()
    except Exception as e:
        print(f"Error fetching TURN credentials from Cloudflare: {e}")
        return fallback_config


@web_app.post("/rooms/{room_id}/offer")
def save_offer(room_id: str, offer: SessionDescription):
    """Caller posts their SDP Offer here."""
    signaling_db[f"{room_id}_offer"] = offer.model_dump()
    return {"status": "Offer saved"}


@web_app.get("/rooms/{room_id}/offer")
def get_offer(room_id: str):
    """Callee fetches the SDP Offer from here."""
    offer = signaling_db.get(f"{room_id}_offer")
    if not offer:
        raise HTTPException(status_code=404, detail="Offer not found yet")
    return offer


@web_app.post("/rooms/{room_id}/answer")
def save_answer(room_id: str, answer: SessionDescription):
    """Callee posts their SDP Answer here."""
    signaling_db[f"{room_id}_answer"] = answer.model_dump()
    return {"status": "Answer saved"}


@web_app.get("/rooms/{room_id}/answer")
def get_answer(room_id: str):
    """Caller fetches the SDP Answer from here."""
    answer = signaling_db.get(f"{room_id}_answer")
    if not answer:
        raise HTTPException(status_code=404, detail="Answer not found yet")
    return answer


@web_app.post("/rooms/{room_id}/candidates/{role}")
def add_candidate(room_id: str, role: str, candidate: ICECandidate):
    """
    Peers post their ICE candidates here.
    Role must be either 'caller' or 'callee'.
    """
    if role not in ["caller", "callee"]:
        raise HTTPException(status_code=400, detail="Role must be caller or callee")

    key = f"{room_id}_{role}_candidates"
    # Read existing candidates, append, and save back to the Modal Dict
    candidates = signaling_db.get(key, [])
    candidates.append(candidate.model_dump())
    signaling_db[key] = candidates

    return {"status": "Candidate saved"}


@web_app.get("/rooms/{room_id}/candidates/{role}")
def get_candidates(room_id: str, role: str):
    """
    Peers fetch the OTHER peer's ICE candidates here.
    If you are the 'caller', fetch 'callee' candidates, and vice-versa.
    """
    key = f"{room_id}_{role}_candidates"
    candidates = signaling_db.get(key, [])
    return candidates


# 4. Expose the FastAPI app to the internet via Modal
@app.function(
    image=image,
    secrets=[
        modal.Secret.from_dict(
            {
                "CLOUDFLARE_API_TOKEN": os.environ.get("CLOUDFLARE_API_TOKEN", ""),
                "CLOUDFLARE_TURN_KEY_ID": os.environ.get("CLOUDFLARE_TURN_KEY_ID", ""),
            }
        )
    ],
)
@modal.asgi_app()
def fastapi_app():
    return web_app
