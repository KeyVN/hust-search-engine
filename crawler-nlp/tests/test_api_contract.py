import unicodedata

from fastapi.testclient import TestClient

from crawler_nlp.main import app

client = TestClient(app)


def test_health_returns_up_status() -> None:
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "UP", "service": "crawler-nlp"}


def test_tokenize_returns_pyvi_segmented_contract_and_ascii() -> None:
    response = client.post(
        "/tokenize",
        json={"text": "ĐẠI HỌC Bách Khoa Hà Nội!", "remove_stopwords": False},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["tokens"] == ["đại_học", "bách_khoa", "hà_nội"]
    assert data["ascii_tokens"] == ["dai_hoc", "bach_khoa", "ha_noi"]
    assert data["segmented"] == "đại_học bách_khoa hà_nội"
    assert data["ascii"] == "dai_hoc bach_khoa ha_noi"


def test_tokenize_is_nfc_and_case_invariant() -> None:
    nfd_text = unicodedata.normalize("NFD", "ĐẠI HỌC Bách Khoa Hà Nội")
    nfc_upper = unicodedata.normalize("NFC", "ĐẠI HỌC BÁCH KHOA HÀ NỘI")
    nfc_lower = unicodedata.normalize("NFC", "đại học bách khoa hà nội")

    resp_nfd = client.post("/tokenize", json={"text": nfd_text, "remove_stopwords": False})
    resp_upper = client.post("/tokenize", json={"text": nfc_upper, "remove_stopwords": False})
    resp_lower = client.post("/tokenize", json={"text": nfc_lower, "remove_stopwords": False})

    assert resp_nfd.status_code == 200
    assert resp_upper.status_code == 200
    assert resp_lower.status_code == 200
    assert resp_nfd.json() == resp_upper.json() == resp_lower.json()


def test_tokenize_handles_real_hust_queries_and_stopwords() -> None:
    query = "Thông báo về học bổng cho sinh viên công nghệ thông tin của Đại học Bách khoa"
    resp_keep = client.post("/tokenize", json={"text": query, "remove_stopwords": False})
    resp_drop = client.post("/tokenize", json={"text": query, "remove_stopwords": True})

    assert resp_keep.status_code == 200
    assert resp_drop.status_code == 200

    keep_tokens = resp_keep.json()["tokens"]
    drop_tokens = resp_drop.json()["tokens"]
    assert "học_bổng" in keep_tokens
    assert "sinh_viên" in keep_tokens
    assert "của" in keep_tokens
    assert "cho" in keep_tokens

    assert "học_bổng" in drop_tokens
    assert "sinh_viên" in drop_tokens
    assert "của" not in drop_tokens
    assert "cho" not in drop_tokens
    assert "về" not in drop_tokens
    assert len(drop_tokens) == len(resp_drop.json()["ascii_tokens"])


def test_tokenize_handles_unaccented_mixed_and_empty_inputs() -> None:
    resp_unaccented = client.post(
        "/tokenize",
        json={"text": "hoc bong sinh vien bach khoa", "remove_stopwords": False},
    )
    assert resp_unaccented.status_code == 200
    unaccented = resp_unaccented.json()
    assert unaccented["segmented"] == unaccented["ascii"]
    assert unaccented["tokens"] == unaccented["ascii_tokens"]
    assert "hoc" in unaccented["tokens"]
    assert any("bach" in tok for tok in unaccented["tokens"])

    resp_mixed = client.post(
        "/tokenize",
        json={"text": "AI/ML & Python 3.12 cho sinh viên CNTT K68!", "remove_stopwords": False},
    )
    assert resp_mixed.status_code == 200
    mixed = resp_mixed.json()
    assert "ai" in mixed["tokens"]
    assert "python" in mixed["tokens"]
    assert "sinh_viên" in mixed["tokens"]
    assert "cntt" in mixed["tokens"]
    assert "k68" in mixed["tokens"]
    assert len(mixed["tokens"]) == len(mixed["ascii_tokens"])

    for raw in ("", "   ", "!!!...---___"):
        resp_empty = client.post("/tokenize", json={"text": raw, "remove_stopwords": False})
        assert resp_empty.status_code == 200
        assert resp_empty.json() == {
            "segmented": "",
            "ascii": "",
            "tokens": [],
            "ascii_tokens": [],
        }
