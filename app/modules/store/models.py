from datetime import datetime

from sqlalchemy import Column, DateTime, Integer, String, Text

from app.core.database import Base


class StockTransferRequest(Base):
    """A location asks another one for stock (e.g. Akwa asks Logpom for 2 HP 15 to sell them)."""
    __tablename__ = "stock_transfer_requests"

    id               = Column(Integer, primary_key=True)
    company_id       = Column(Integer, nullable=False, index=True)
    product_id       = Column(Integer, nullable=False)
    quantity         = Column(Integer, nullable=False)
    from_location_id = Column(Integer, nullable=True)    # None: stock not placed yet
    to_location_id   = Column(Integer, nullable=False)
    status           = Column(String(20), nullable=False, default="pending")  # pending | sent | refused | cancelled
    note             = Column(Text, nullable=True)
    answer           = Column(Text, nullable=True)       # reason when refused
    requested_by     = Column(Integer, nullable=False)
    answered_by      = Column(Integer, nullable=True)
    created_at       = Column(DateTime, default=datetime.utcnow, nullable=False)
    answered_at      = Column(DateTime, nullable=True)
