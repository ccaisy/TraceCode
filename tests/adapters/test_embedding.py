from types import SimpleNamespace

import pytest

from tracecode.adapters.embedding import HashingEmbedding, OpenAICompatibleEmbedding, OpenAIEmbeddingSettings


class FakeEmbeddingsAPI:
    def __init__(self, shuffle: bool = False, drop: bool = False) -> None:
        self.calls: list[dict] = []
        self.shuffle = shuffle
        self.drop = drop

    async def create(self, *, model: str, input: list[str]):
        self.calls.append({"model": model, "input": input})
        data = [SimpleNamespace(index=i, embedding=[float(len(t)), float(i)]) for i, t in enumerate(input)]
        if self.shuffle:
            data.reverse()
        if self.drop:
            data = data[:-1]
        return SimpleNamespace(data=data)


def client(api: FakeEmbeddingsAPI):
    return SimpleNamespace(embeddings=api)


async def test_openai_compatible_batches_and_restores_order(monkeypatch):
    monkeypatch.setattr("tracecode.adapters.embedding.openai_compat.MAX_BATCH", 2)
    api = FakeEmbeddingsAPI(shuffle=True)
    emb = OpenAICompatibleEmbedding(OpenAIEmbeddingSettings(api_key="k", model="m", dim=2), client=client(api))
    vecs = await emb.embed(["a", "bb", "ccc"])
    assert vecs == [[1.0, 0.0], [2.0, 1.0], [3.0, 0.0]]
    assert [c["input"] for c in api.calls] == [["a", "bb"], ["ccc"]]
    assert {c["model"] for c in api.calls} == {"m"}
    assert (emb.name, emb.dim) == ("m", 2)


async def test_openai_compatible_rejects_short_response():
    emb = OpenAICompatibleEmbedding(OpenAIEmbeddingSettings(api_key="k"), client=client(FakeEmbeddingsAPI(drop=True)))
    with pytest.raises(ValueError):
        await emb.embed(["a", "b"])


def test_openai_compatible_sdk_client_never_retries():
    emb = OpenAICompatibleEmbedding(OpenAIEmbeddingSettings(api_key="k"))
    assert emb._client.max_retries == 0


async def test_hashing_embedding_is_deterministic_and_normalized():
    emb = HashingEmbedding(dim=16)
    [a1], [a2] = await emb.embed(["pytest 测试"]), await emb.embed(["pytest 测试"])
    assert a1 == a2
    assert sum(x * x for x in a1) == pytest.approx(1.0)
    assert await emb.embed([""]) == [[0.0] * 16]


async def test_fastembed_local_model_when_installed():
    pytest.importorskip("fastembed")
    from tracecode.adapters.embedding.local import FastEmbedEmbedding

    try:
        emb = FastEmbedEmbedding()
    except Exception as e:  # first use downloads the model; offline runs skip
        pytest.skip(f"model unavailable: {e}")
    [v] = await emb.embed(["用户偏好 pytest"])
    assert len(v) == emb.dim
