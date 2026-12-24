"""POST /api/v1/translate: Indian-language text into English, the language told first, one result per text; only
Indian-script text is sent, and no answer names the service."""
import json

import httpx
from fastapi.testclient import TestClient

from app.main import create_app
from app.sarvam import Sarvam
from app.settings import Settings

KNOWN = {  # what the stand-in knows: text -> (its language, its English)
    "गव्हाचे पीठ 10 किलो": ("mr-IN", "Wheat flour 10 kg"),
    "آج موسم اچھا ہے": ("ur-IN", "The weather is good today."),
    "ಶ್ರೀ ಲಕ್ಷ್ಮಿ": ("kn-IN", "Sri Lakshmi"),
}


def stand_in(sent):
    """Sarvam's /text-lid, /translate and /transliterate as its docs describe them."""
    def handle(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        sent.append((request.url.path, body))
        if body["input"] == "विफल":
            return httpx.Response(429, json={"error": {"message": "Quota exceeded", "code": "insufficient_quota_error"}})
        language, english = KNOWN[body["input"]]
        if request.url.path == "/text-lid":
            return httpx.Response(200, json={"request_id": None, "language_code": language, "script_code": None})
        assert body["target_language_code"] == "en-IN"
        field = "transliterated_text" if request.url.path == "/transliterate" else "translated_text"
        return httpx.Response(200, json={"request_id": None, field: english, "source_language_code": language})
    return httpx.MockTransport(handle)


def client(sent, **settings):
    return TestClient(create_app(Settings(model_url="http://127.0.0.1:9", **settings), sarvam=Sarvam("k", stand_in(sent))))


def test_the_language_is_told_first_then_the_more_accurate_model_translates():
    sent = []
    with client(sent) as c:
        auto = c.post("/api/v1/translate", json={"texts": ["गव्हाचे पीठ 10 किलो"]}).json()["results"][0]
        assert auto == {"text": "गव्हाचे पीठ 10 किलो", "english": "Wheat flour 10 kg", "source": "mr-IN", "language": "Marathi", "error": ""}
        assert [path for path, _ in sent] == ["/text-lid", "/translate"]
        assert sent[1][1] == {"input": "गव्हाचे पीठ 10 किलो", "source_language_code": "mr-IN", "target_language_code": "en-IN", "model": "sarvam-translate:v1"}

        sent.clear()  # a named language skips the detection: also the 12 Sarvam cannot tell by itself
        urdu = c.post("/api/v1/translate", json={"texts": ["آج موسم اچھا ہے"], "source": "ur-IN"}).json()["results"][0]
        assert urdu["english"] == "The weather is good today." and urdu["language"] == "Urdu" and [p for p, _ in sent] == ["/translate"]

        sent.clear()  # text with no Indian script comes back as it is and is not sent, even with a language named
        for source in ("auto", "hi-IN"):
            english = c.post("/api/v1/translate", json={"texts": ["Rice 5 kg", "GSTIN 29ABCDE1234F1Z5", "₹ 340.00"], "source": source}).json()
            assert [r["english"] for r in english["results"]] == ["Rice 5 kg", "GSTIN 29ABCDE1234F1Z5", "₹ 340.00"] and sent == []


def test_spell_writes_a_name_in_english_letters():
    sent = []
    with client(sent) as c:
        name = c.post("/api/v1/translate", json={"texts": ["ಶ್ರೀ ಲಕ್ಷ್ಮಿ"], "mode": "spell"}).json()["results"][0]
        assert name["english"] == "Sri Lakshmi" and [p for p, _ in sent] == ["/transliterate"] and "model" not in sent[0][1]
        assert c.post("/api/v1/translate", json={"texts": ["x"], "mode": "spell", "source": "ur-IN"}).status_code == 422


def test_each_text_once_and_one_failure_does_not_stop_the_rest():
    sent = []
    with client(sent) as c:
        results = c.post("/api/v1/translate", json={"texts": ["गव्हाचे पीठ 10 किलो", "विफल", "गव्हाचे पीठ 10 किलो", ""]}).json()["results"]
    assert [r["english"] for r in results] == ["Wheat flour 10 kg", "", "Wheat flour 10 kg", ""]  # in the order sent
    assert results[1]["error"] == "Translation failed: Quota exceeded" and results[0]["error"] == ""
    assert sum(body["input"] == "गव्हाचे पीठ 10 किलो" for _, body in sent) == 2  # detected and translated once, for both


def test_wrong_requests_are_refused_with_the_reason():
    with client([]) as c:
        assert c.post("/api/v1/translate", json={"texts": ["x"], "source": "fr-FR"}).status_code == 422
        assert c.post("/api/v1/translate", json={"texts": ["x"], "source": "en-IN"}).status_code == 422  # into English only
        assert c.post("/api/v1/translate", json={"texts": []}).status_code == 422
        assert c.post("/api/v1/translate", json={"texts": ["x"] * 51}).status_code == 422
        long = c.post("/api/v1/translate", json={"texts": ["क" * 1500]})
        assert long.status_code == 422 and "up to 2000" in long.text  # "auto" takes 1000
        assert c.post("/api/v1/translate", json={"texts": ["क" * 3000], "source": "hi-IN"}).status_code == 422
    with TestClient(create_app(Settings(model_url="http://127.0.0.1:9"))) as c:  # no key, no Sarvam
        off = c.post("/api/v1/translate", json={"texts": ["नमस्ते"]})
        assert off.status_code == 503 and "turned off" in off.text and "Sarvam" not in off.text
    with client([], api_key="secret") as c:  # the service's key guards it like every other route
        assert c.post("/api/v1/translate", json={"texts": ["Rice 5 kg"]}).status_code == 401
        assert c.post("/api/v1/translate", json={"texts": ["Rice 5 kg"]}, headers={"X-API-Key": "secret"}).status_code == 200
