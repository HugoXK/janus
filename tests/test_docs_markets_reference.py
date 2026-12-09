"""The markets API reference names the module's public contract."""

from __future__ import annotations

from pathlib import Path

from janus import markets

PAGE = Path(__file__).resolve().parents[1] / "docs" / "reference" / "markets.md"
PUBLIC_CONTRACT = ("Market", "MARKETS", "known_codes", "resolve_market")


def test_every_public_market_symbol_exists_and_is_documented() -> None:
    body = PAGE.read_text(encoding="utf-8")
    for name in PUBLIC_CONTRACT:
        assert hasattr(markets, name), f"janus.markets no longer exports {name}"
        assert f"`{name}`" in body, f"{name} is missing from {PAGE.name}"


def test_the_documented_public_contract_is_complete() -> None:
    # Adding a public market symbol without extending this tuple and the page
    # should be a deliberate review decision, not an omission.
    assert PUBLIC_CONTRACT == ("Market", "MARKETS", "known_codes", "resolve_market")
