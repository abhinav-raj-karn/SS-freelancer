"""Face capture / embedding / matching.

Runs fully locally. In normal use it uses insightface (buffalo_l, CPU).
FACE_MODE=mock produces deterministic embeddings so the app can be tested
without downloading a model or attaching a webcam.
"""

from __future__ import annotations

import hashlib
import math
from array import array
from typing import Iterable

from . import config


def vector_from_blob(blob: bytes) -> array:
    vector = array("f")
    vector.frombytes(blob)
    return vector


def normalize(vector: array) -> array:
    norm = math.sqrt(math.fsum(component * component for component in vector))
    if norm == 0:
        return vector
    return array("f", (component / norm for component in vector))


def cosine(left: array, right: array) -> float:
    if len(left) != len(right) or not left:
        return 0.0
    return math.fsum(a * b for a, b in zip(left, right))


def aggregate(vectors: Iterable[array]) -> bytes | None:
    collected = list(vectors)
    if not collected:
        return None
    size = len(collected[0])
    if any(len(vector) != size for vector in collected):
        return None
    averaged = array(
        "f", (math.fsum(v[i] for v in collected) / len(collected) for i in range(size))
    )
    return normalize(averaged).tobytes()


class FaceService:
    def __init__(self) -> None:
        self.mode = config.FACE_MODE
        self.app = None
        self.np = None
        self.cv2 = None
        if self.mode == "mock":
            return
        import numpy as np
        import cv2
        from insightface.app import FaceAnalysis

        self.np = np
        self.cv2 = cv2
        self.app = FaceAnalysis(
            name="buffalo_l",
            root=str(config.DATA_DIR),
            providers=["CPUExecutionProvider"],
        )
        self.app.prepare(ctx_id=-1, det_size=(640, 640))

    def _mock_embedding(self, frame: bytes) -> tuple[array, float]:
        # 16 independent hashes -> 512 bytes -> 512 floats. This is only for UI
        # testing; real matching uses insightface embeddings.
        material = b"".join(hashlib.sha256(frame + bytes([index])).digest() for index in range(16))
        raw = array("f", ((byte - 127.5) / 127.5 for byte in material))
        return normalize(raw), 1.0

    def _real_embedding(self, frame: bytes) -> tuple[array, float] | None:
        image = self.cv2.imdecode(self.np.frombuffer(frame, self.np.uint8), self.cv2.IMREAD_COLOR)
        if image is None:
            return None
        faces = self.app.get(image)
        if len(faces) != 1:  # multiple/no faces are sent to review instead of guessing
            return None
        face = faces[0]
        vector = array("f", (float(value) for value in face.embedding))
        return normalize(vector), float(face.det_score)

    def embed_frames(self, frames: list[bytes]) -> dict:
        found: list[tuple[array, float]] = []
        for frame in frames:
            result = (
                self._mock_embedding(frame)
                if self.mode == "mock"
                else self._real_embedding(frame)
            )
            if result is not None:
                found.append(result)
        found.sort(key=lambda item: item[1], reverse=True)
        top = found[:3]
        return {
            "embedding": aggregate(vector for vector, _ in top),
            "valid_frames": len(found),
            "total_frames": len(frames),
            "det_score": top[0][1] if top else 0.0,
        }

    def match(self, embedding: bytes, candidates: list[tuple[int, bytes]]) -> tuple[int | None, float]:
        query = vector_from_blob(embedding)
        best_id: int | None = None
        best_score = 0.0
        for candidate_id, stored in candidates:
            score = cosine(query, vector_from_blob(stored))
            if score > best_score:
                best_id, best_score = candidate_id, score
        return best_id, best_score


_face_service: FaceService | None = None


def get_face_service() -> FaceService:
    global _face_service
    if _face_service is None:
        _face_service = FaceService()
    return _face_service
