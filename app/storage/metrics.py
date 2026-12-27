"""Anonymous hourly counters. No text, usernames, message or sender identifiers."""

from datetime import datetime

from sqlalchemy import BigInteger, DateTime, String, Integer
from sqlalchemy.orm import Mapped, mapped_column

from app.storage.db import Base


class DecisionHour(Base):
    __tablename__ = "decision_hours"

    hour: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    account_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    agent_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    chat_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    route: Mapped[str] = mapped_column(String(32), primary_key=True)
    reason: Mapped[str] = mapped_column(String(48), primary_key=True)
    amount: Mapped[int] = mapped_column(BigInteger, nullable=False)
