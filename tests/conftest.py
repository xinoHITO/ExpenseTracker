import io

import pytest
from PIL import Image

from expense_tracker.messages import ReceiptJob


@pytest.fixture
def job() -> ReceiptJob:
    return ReceiptJob(
        update_id=1001,
        chat_id=42,
        message_id=7,
        user_id=42,
        file_id="FILE",
        file_unique_id="UNIQ",
        caption="lunch",
        sent_at=1_760_000_000,
    )


@pytest.fixture
def jpeg_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (3000, 2000), "white").save(buf, format="JPEG")
    return buf.getvalue()
