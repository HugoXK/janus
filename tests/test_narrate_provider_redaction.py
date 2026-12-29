from __future__ import annotations

import json

from janus.brief.narrate import provider_narration


def test_provider_prompt_redacts_credentials_in_fact_text(monkeypatch) -> None:
    token = "sk-" + "live-9f3c2a1b4d"
    payload = {
        "as_of": "2026-02-10T00:00:00+00:00",
        "sections": [
            {
                "name": "regime",
                "lines": [
                    {
                        "text": (
                            "regime=risk-on volatility=0.12 "
                            f"per {token} "
                            "[source=obs-1 as_of=2026-02-10T00:00:00+00:00]"
                        ),
                        "source": "obs-1",
                        "as_of": "2026-02-10T00:00:00+00:00",
                    }
                ],
            }
        ],
    }
    reply = {
        "sentences": [
            {
                "text": "The regime is risk-on with volatility 0.12.",
                "citations": ["regime#0"],
            }
        ]
    }
    captured: dict[str, str] = {}

    class Response:
        def __enter__(self) -> Response:
            return self

        def __exit__(self, *args: object) -> bool:
            return False

        def read(self) -> bytes:
            return json.dumps(
                {"choices": [{"message": {"content": json.dumps(reply)}}]}
            ).encode("utf-8")

    def fake_urlopen(request, timeout: float) -> Response:
        captured["url"] = request.full_url
        captured["body"] = request.data.decode("utf-8")
        return Response()

    monkeypatch.setattr(
        "janus.brief.narrate.urllib.request.urlopen",
        fake_urlopen,
    )

    result = provider_narration(
        payload,
        base_url="http://provider.test/v1",
        api_key="local-test-key",
    )

    assert result["provider"] == "provider"
    assert captured["url"] == "http://provider.test/v1/chat/completions"
    assert token not in captured["body"]
    assert "***" in captured["body"]
    # The prompt still carries the citation id, number and direction used by
    # the validator; redaction masks the credential, it does not drop content.
    assert "regime#0" in captured["body"]
    assert "0.12" in captured["body"]
    assert "risk-on" in captured["body"]
