from app import config
from app.face_service import FaceService


def test_mock_embeddings_are_deterministic_and_match(monkeypatch):
    monkeypatch.setattr(config, "FACE_MODE", "mock")
    service = FaceService()
    first = service.embed_frames([b"frame-one", b"frame-one", b"frame-one"])
    second = service.embed_frames([b"frame-one", b"frame-one", b"frame-one"])
    other = service.embed_frames([b"another-person", b"another-person", b"another-person"])

    assert first["valid_frames"] == 3
    assert first["embedding"] == second["embedding"]

    candidates = [(1, first["embedding"])]
    _, other_score = service.match(other["embedding"], candidates)
    assert other_score < 0.5

    employee_id, score = service.match(second["embedding"], candidates)
    assert employee_id == 1
    assert score > 0.99
