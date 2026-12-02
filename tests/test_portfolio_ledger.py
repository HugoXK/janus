from __future__ import annotations

import sqlite3
import threading

import pytest

from janus.memory.store import JanusStore
from janus.portfolio.ledger import (
    PortfolioError,
    PortfolioIntegrityError,
    PortfolioLedger,
    PortfolioNotFound,
    _canonical,
    _digest,
)

T0 = "2026-03-01T00:00:00+00:00"
T1 = "2026-03-02T00:00:00+00:00"
T2 = "2026-03-03T00:00:00+00:00"
T3 = "2026-03-04T00:00:00+00:00"


@pytest.fixture
def ledger(tmp_path):
    store = JanusStore(tmp_path / "portfolio.sqlite")
    yield PortfolioLedger(store)
    store.close()


def _open(ledger: PortfolioLedger, cash: float = 100_000.0) -> None:
    ledger.open_account("acct", as_of=T0, opening_cash=cash)


def test_open_account_is_the_first_event(ledger: PortfolioLedger) -> None:
    state = ledger.open_account("acct", as_of=T0, opening_cash=100_000.0)
    assert state.account_id == "acct"
    assert state.currency == "USD"
    assert state.cash == pytest.approx(100_000.0)
    assert state.nav == pytest.approx(100_000.0)
    assert state.high_water_mark == pytest.approx(100_000.0)
    assert state.drawdown == 0.0
    assert state.positions == {}
    assert len(state.state_hash) == 64
    events = ledger.store.connection.execute(
        "SELECT kind FROM portfolio_event ORDER BY seq"
    ).fetchall()
    assert [row["kind"] for row in events] == ["open"]


def test_duplicate_account_is_refused(ledger: PortfolioLedger) -> None:
    _open(ledger)
    with pytest.raises(PortfolioError, match="already exists"):
        ledger.open_account("acct", as_of=T1, opening_cash=1.0)


def test_buy_moves_cash_and_values_the_position_at_the_fill(ledger: PortfolioLedger) -> None:
    _open(ledger)
    state = ledger.record_fill(
        "acct",
        as_of=T1,
        symbol="AAPL",
        side="buy",
        quantity=100,
        price=25.0,
        source="test",
    )
    assert state.cash == pytest.approx(97_500.0)
    # No mark yet: valued at the last fill, never at zero.
    assert state.nav == pytest.approx(100_000.0)
    assert state.positions["AAPL"].quantity == 100
    assert state.positions["AAPL"].avg_cost == pytest.approx(25.0)
    assert state.positions["AAPL"].mark == pytest.approx(25.0)
    assert state.positions["AAPL"].priced is False
    assert state.unpriced == ("AAPL",)
    assert state.weights["AAPL"] == pytest.approx(0.025)


def test_fees_are_part_of_the_cost_basis(ledger: PortfolioLedger) -> None:
    _open(ledger)
    state = ledger.record_fill(
        "acct",
        as_of=T1,
        symbol="AAPL",
        side="buy",
        quantity=100,
        price=25.0,
        fees=10.0,
        source="test",
    )
    assert state.cash == pytest.approx(97_490.0)
    assert state.positions["AAPL"].avg_cost == pytest.approx(25.10)


def test_mark_prices_the_position_and_clears_unpriced(ledger: PortfolioLedger) -> None:
    _open(ledger)
    ledger.record_fill(
        "acct",
        as_of=T1,
        symbol="AAPL",
        side="buy",
        quantity=100,
        price=25.0,
        source="test",
    )
    state = ledger.record_mark("acct", as_of=T2, symbol="AAPL", price=30.0, source="test")
    assert state.positions["AAPL"].mark == pytest.approx(30.0)
    assert state.positions["AAPL"].priced is True
    assert state.unpriced == ()
    assert state.nav == pytest.approx(100_500.0)
    assert state.high_water_mark == pytest.approx(100_500.0)
    assert state.drawdown == 0.0


def test_drawdown_tracks_the_high_water_mark(ledger: PortfolioLedger) -> None:
    _open(ledger)
    ledger.record_fill(
        "acct",
        as_of=T1,
        symbol="AAPL",
        side="buy",
        quantity=100,
        price=25.0,
        source="test",
    )
    ledger.record_mark("acct", as_of=T2, symbol="AAPL", price=30.0, source="test")
    state = ledger.record_mark("acct", as_of=T3, symbol="AAPL", price=27.0, source="test")
    assert state.high_water_mark == pytest.approx(100_500.0)
    assert state.nav == pytest.approx(100_200.0)
    assert state.drawdown == pytest.approx(300.0 / 100_500.0, abs=1e-12)


def test_partial_sell_keeps_the_average_cost(ledger: PortfolioLedger) -> None:
    _open(ledger)
    ledger.record_fill(
        "acct",
        as_of=T1,
        symbol="AAPL",
        side="buy",
        quantity=100,
        price=25.0,
        source="test",
    )
    state = ledger.record_fill(
        "acct",
        as_of=T2,
        symbol="AAPL",
        side="sell",
        quantity=40,
        price=30.0,
        source="test",
    )
    assert state.positions["AAPL"].quantity == 60
    assert state.positions["AAPL"].avg_cost == pytest.approx(25.0)
    assert state.cash == pytest.approx(98_700.0)


def test_selling_everything_removes_the_position(ledger: PortfolioLedger) -> None:
    _open(ledger)
    ledger.record_fill(
        "acct",
        as_of=T1,
        symbol="AAPL",
        side="buy",
        quantity=100,
        price=25.0,
        source="test",
    )
    state = ledger.record_fill(
        "acct",
        as_of=T2,
        symbol="AAPL",
        side="sell",
        quantity=100,
        price=30.0,
        source="test",
    )
    assert state.positions == {}
    assert state.cash == pytest.approx(100_500.0)


def test_oversell_is_refused_and_writes_nothing(ledger: PortfolioLedger) -> None:
    _open(ledger)
    with pytest.raises(PortfolioError, match="long-only"):
        ledger.record_fill(
            "acct",
            as_of=T1,
            symbol="AAPL",
            side="sell",
            quantity=1,
            price=25.0,
            source="test",
        )
    count = ledger.store.connection.execute(
        "SELECT COUNT(*) AS n FROM portfolio_event"
    ).fetchone()["n"]
    assert count == 1


def test_short_side_is_refused(ledger: PortfolioLedger) -> None:
    _open(ledger)
    with pytest.raises(PortfolioError, match="side"):
        ledger.record_fill(
            "acct",
            as_of=T1,
            symbol="AAPL",
            side="short",
            quantity=1,
            price=25.0,
            source="test",
        )


def test_unknown_account_is_refused(ledger: PortfolioLedger) -> None:
    with pytest.raises(PortfolioNotFound):
        ledger.state("nope", as_of=T0)
    with pytest.raises(PortfolioNotFound):
        ledger.record_fill(
            "nope",
            as_of=T0,
            symbol="AAPL",
            side="buy",
            quantity=1,
            price=10.0,
            source="test",
        )


@pytest.mark.parametrize(
    ("field", "overrides"),
    [
        ("quantity", {"quantity": 0}),
        ("quantity", {"quantity": -5}),
        ("price", {"price": 0.0}),
        ("fees", {"fees": -1.0}),
        ("source", {"source": ""}),
        ("symbol", {"symbol": " "}),
    ],
)
def test_fill_validation_names_the_field(
    ledger: PortfolioLedger, field: str, overrides: dict
) -> None:
    _open(ledger)
    params = dict(
        as_of=T1, symbol="AAPL", side="buy", quantity=10, price=25.0, source="test"
    )
    params.update(overrides)
    with pytest.raises(PortfolioError) as excinfo:
        ledger.record_fill("acct", **params)
    assert field in str(excinfo.value)


def test_as_of_cannot_move_backwards(ledger: PortfolioLedger) -> None:
    _open(ledger)
    ledger.record_fill(
        "acct", as_of=T2, symbol="AAPL", side="buy", quantity=1, price=10.0, source="t"
    )
    with pytest.raises(PortfolioError, match="precedes the last event"):
        ledger.record_mark("acct", as_of=T1, symbol="AAPL", price=11.0, source="t")


def test_replay_before_later_events_is_byte_identical(ledger: PortfolioLedger) -> None:
    _open(ledger)
    ledger.record_fill(
        "acct", as_of=T1, symbol="AAPL", side="buy", quantity=100, price=25.0, source="t"
    )
    first = ledger.state("acct", as_of=T1)
    ledger.record_mark("acct", as_of=T2, symbol="AAPL", price=40.0, source="t")
    ledger.record_fill(
        "acct", as_of=T3, symbol="AAPL", side="buy", quantity=10, price=40.0, source="t"
    )
    second = ledger.state("acct", as_of=T1)
    assert second.state_hash == first.state_hash
    assert second.to_dict() == first.to_dict()


def test_same_as_of_twice_hashes_identically(ledger: PortfolioLedger) -> None:
    _open(ledger)
    ledger.record_fill(
        "acct", as_of=T1, symbol="AAPL", side="buy", quantity=100, price=25.0, source="t"
    )
    ledger.record_mark("acct", as_of=T2, symbol="AAPL", price=26.5, source="t")
    first = ledger.state("acct", as_of=T2)
    second = ledger.state("acct", as_of=T2)
    assert first.state_hash == second.state_hash
    assert first.to_dict() == second.to_dict()


def test_naive_as_of_is_refused(ledger: PortfolioLedger) -> None:
    with pytest.raises(PortfolioError, match="timezone-aware"):
        ledger.open_account("acct", as_of="2026-03-01T00:00:00", opening_cash=1.0)


def test_events_are_append_only(ledger: PortfolioLedger) -> None:
    _open(ledger)
    connection = ledger.store.connection
    with pytest.raises(sqlite3.IntegrityError):
        connection.execute("UPDATE portfolio_event SET payload = '{}'")
    with pytest.raises(sqlite3.IntegrityError):
        connection.execute("DELETE FROM portfolio_event")
    connection.rollback()


def test_every_write_is_chained(ledger: PortfolioLedger) -> None:
    _open(ledger)
    ledger.record_fill(
        "acct", as_of=T1, symbol="AAPL", side="buy", quantity=10, price=25.0, source="t"
    )
    ledger.record_mark("acct", as_of=T2, symbol="AAPL", price=26.0, source="t")
    rows = ledger.store.connection.execute(
        "SELECT ref_id FROM audit_entry WHERE kind = 'portfolio_event' ORDER BY seq"
    ).fetchall()
    event_ids = [
        row["event_id"]
        for row in ledger.store.connection.execute(
            "SELECT event_id FROM portfolio_event ORDER BY seq"
        ).fetchall()
    ]
    assert [row["ref_id"] for row in rows] == event_ids


def test_state_before_the_account_opened_is_refused(ledger: PortfolioLedger) -> None:
    _open(ledger)
    with pytest.raises(PortfolioError, match="precedes account opening"):
        ledger.state("acct", as_of="2026-02-01T00:00:00+00:00")


class _PausingLedger(PortfolioLedger):
    """Pause after the guard read, inside the write transaction."""

    def __init__(self, store: JanusStore) -> None:
        super().__init__(store)
        self.pause = False
        self.reached = threading.Event()
        self.release = threading.Event()

    def _next_seq(self, account_id: str) -> int:
        if self.pause:
            self.reached.set()
            assert self.release.wait(10), "paused writer was never released"
        return super()._next_seq(account_id)


def test_second_writer_cannot_oversell_while_the_first_holds_the_account(
    tmp_path,
) -> None:
    path = tmp_path / "two-writers.sqlite"
    store_a = JanusStore(path)
    store_b = JanusStore(path)
    try:
        ledger_a = _PausingLedger(store_a)
        ledger_b = PortfolioLedger(store_b)
        ledger_a.open_account("acct", as_of=T0, opening_cash=1_000.0)
        ledger_a.record_fill(
            "acct", as_of=T1, symbol="AAPL", side="buy", quantity=10, price=10.0,
            source="seed",
        )

        ledger_a.pause = True
        errors: dict[str, BaseException] = {}

        def sell_a() -> None:
            try:
                ledger_a.record_fill(
                    "acct", as_of=T2, symbol="AAPL", side="sell", quantity=10,
                    price=10.0, source="a",
                )
            except BaseException as exc:  # pragma: no cover - failure path
                errors["A"] = exc

        thread_a = threading.Thread(target=sell_a, daemon=True)
        thread_a.start()
        assert ledger_a.reached.wait(10), "first writer never reached the append"

        done_b = threading.Event()

        def sell_b() -> None:
            try:
                ledger_b.record_fill(
                    "acct", as_of=T2, symbol="AAPL", side="sell", quantity=10,
                    price=10.0, source="b",
                )
            except BaseException as exc:
                errors["B"] = exc
            finally:
                done_b.set()

        thread_b = threading.Thread(target=sell_b, daemon=True)
        thread_b.start()
        # The second writer must block on BEGIN IMMEDIATE; if it can finish
        # while the first still holds the account, its guard read was stale.
        assert not done_b.wait(0.5), "second writer got through the open account"

        ledger_a.release.set()
        thread_a.join(10)
        thread_b.join(10)

        assert "A" not in errors
        rejection = errors.get("B")
        assert isinstance(rejection, PortfolioError), rejection
        assert "long-only" in str(rejection)

        rows = store_a.connection.execute(
            "SELECT kind FROM portfolio_event ORDER BY seq"
        ).fetchall()
        assert [row["kind"] for row in rows] == ["open", "fill", "fill"]
        state = ledger_b.state("acct", as_of=T2)
        assert state.positions == {}
        assert state.cash == pytest.approx(1_000.0)
    finally:
        store_a.close()
        store_b.close()


def test_replay_reports_an_oversold_ledger_as_an_integrity_error(
    ledger: PortfolioLedger,
) -> None:
    _open(ledger)
    ledger.record_fill(
        "acct", as_of=T1, symbol="AAPL", side="buy", quantity=10, price=10.0,
        source="t",
    )
    ledger.record_fill(
        "acct", as_of=T2, symbol="AAPL", side="sell", quantity=10, price=10.0,
        source="t",
    )
    payload = {
        "symbol": "AAPL",
        "side": "sell",
        "quantity": 10,
        "price": 10.0,
        "fees": 0.0,
        "source": "tamper",
    }
    record = {
        "account_id": "acct",
        "seq": 4,
        "kind": "fill",
        "as_of": T3,
        "payload": payload,
    }
    ledger.store.connection.execute(
        """
        INSERT INTO portfolio_event
        (event_id, account_id, seq, kind, as_of, payload, digest)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        ("tampered", "acct", 4, "fill", T3, _canonical(payload), _digest(record)),
    )
    ledger.store.connection.commit()

    with pytest.raises(PortfolioIntegrityError) as excinfo:
        ledger.state("acct", as_of=T3)
    assert "long-only invariant" in str(excinfo.value)
    assert "sells 10 AAPL against a stored holding of 0" in str(excinfo.value)
