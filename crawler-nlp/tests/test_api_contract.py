import unicodedata

from fastapi.testclient import TestClient

from crawler_nlp.main import app

client = TestClient(app)


def test_health_returns_up_status() -> None:
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "UP", "service": "crawler-nlp"}


def test_tokenize_stub_returns_contract_fields_and_lowercased_ascii() -> None:
    response = client.post(
        "/tokenize",
        json={"text": "ĐẠI HỌC Bách Khoa Hà Nội!", "remove_stopwords": False},
    )
    assert response.status_code == 200
    assert response.json() == {
        "segmented": "đại học bách khoa hà nội",
        "ascii": "dai hoc bach khoa ha noi",
        "tokens": ["đại", "học", "bách", "khoa", "hà", "nội"],
        "ascii_tokens": ["dai", "hoc", "bach", "khoa", "ha", "noi"],
    }


def test_tokenize_stub_is_nfc_invariant() -> None:
    nfd_text = unicodedata.normalize("NFD", "Trần Đại Nghĩa")
    nfc_text = unicodedata.normalize("NFC", "Trần Đại Nghĩa")

    nfd_resp = client.post("/tokenize", json={"text": nfd_text, "remove_stopwords": False})
    nfc_resp = client.post("/tokenize", json={"text": nfc_text, "remove_stopwords": False})

    assert nfd_resp.status_code == 200
    assert nfc_resp.status_code == 200
    assert nfd_resp.json() == nfc_resp.json()
    assert nfc_resp.json()["ascii"] == "tran dai nghia"


def test_tokenize_stub_handles_empty_or_whitespace_input() -> None:
    response = client.post("/tokenize", json={"text": "   ", "remove_stopwords": False})
    assert response.status_code == 200
    assert response.json() == {
        "segmented": "",
        "ascii": "",
        "tokens": [],
        "ascii_tokens": [],
    }
