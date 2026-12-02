"""Cash the ledger took from the broker's books or credited on its own
account: regulatory fees (keyed on the broker's activity id) and
distributions (keyed on symbol and ex-date). The unique constraint is what
makes each of them happen once, whatever the code around it does."""

from sqlalchemy import Float, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from midas.models.base import Base, PKMixin, TimestampMixin


class CashIncome(PKMixin, TimestampMixin, Base):
    __tablename__ = "cash_income"
    __table_args__ = (UniqueConstraint("kind", "key", name="uq_cash_income_kind_key"),)

    # fee | distribution | broker_div (a broker DIV activity already adopted)
    kind: Mapped[str] = mapped_column(String(20))
    key: Mapped[str] = mapped_column(String(160))
    symbol: Mapped[str] = mapped_column(String(32), default="")
    event_date: Mapped[str] = mapped_column(String(10), default="")
    # a distribution's pay date, when the source gives one: a broker DIV
    # activity is matched to a prior bucket credit by symbol and pay date
    pay_date: Mapped[str] = mapped_column(String(10), default="")
    # signed dollars. fee: the broker's net_amount (negative); distribution:
    # what went to the bucket (0 when skipped or paid by the broker)
    amount: Mapped[float] = mapped_column(Float, default=0.0)
    # where it went: cash | bucket | none | unmatched (a broker DIV adopted
    # into cash that no distribution has claimed yet)
    destination: Mapped[str] = mapped_column(String(10), default="none")
