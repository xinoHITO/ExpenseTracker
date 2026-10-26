"""Small admin CLI: `expense-db init | recent | month YYYY-MM | try IMAGE`."""

from __future__ import annotations

import argparse
import datetime as dt
import io
import json
import time
from pathlib import Path

from PIL import Image

from .config import get_settings
from .db import ExpenseStore, init_db, make_engine


def main() -> None:
    parser = argparse.ArgumentParser(prog="expense-db")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init", help="create the tables")
    recent = sub.add_parser("recent", help="list the latest expenses")
    recent.add_argument("-n", type=int, default=20)
    month = sub.add_parser("month", help="totals by category for a month")
    month.add_argument("month", nargs="?", help="YYYY-MM, default current month")
    try_ = sub.add_parser("try", help="run the model on a local image without saving")
    try_.add_argument("image", type=Path)
    try_.add_argument("--caption")
    args = parser.parse_args()

    s = get_settings()

    if args.cmd == "try":
        from .extractor import OllamaExtractor
        from .preprocess import prepare_image

        extractor = OllamaExtractor(
            s.ollama_url, s.ollama_model, s.ollama_keep_alive, s.ollama_timeout_seconds,
            s.default_currency, s.review_confidence_threshold,
            text_model=s.ollama_text_model, mode=s.extraction_mode, num_ctx=s.ollama_num_ctx,
            extract_line_items=s.extract_line_items,
        )

        width = 0
        height = 0
        with Image.open(io.BytesIO(args.image.read_bytes())) as img:
            width = img.width
            height = img.height

        image = prepare_image(args.image.read_bytes(), s.max_image_side)
        started = time.perf_counter()
        result = extractor.extract(image, args.caption)
        elapsed = time.perf_counter() - started
        print(f"model: {result.model} ({s.extraction_mode})")
        print(json.dumps(result.receipt.model_dump(mode="json"), indent=2, ensure_ascii=False))
        print("issues:", result.issues or "none")
        print(f"took {elapsed:.1f} s")
        if s.debug_mode:
            print(f"image: {len(image) // 1024} KB, longest side {max(width,height)} px capped at {s.max_image_side} px, context {s.ollama_num_ctx}")
            for usage in result.usage:
                print("tokens:", usage)
        return

    engine = make_engine(s.database_url)
    init_db(engine)
    store = ExpenseStore(engine)

    if args.cmd == "init":
        print("tables ready")
    elif args.cmd == "recent":
        for e in store.recent(args.n):
            flag = " ⚠" if e.needs_review else ""
            print(f"#{e.id:<5} {e.purchase_date or '----------'}  {e.currency} {e.total or 0:>9.2f}  "
                  f"{e.category:<13} {e.merchant or '?'}{flag}")
    elif args.cmd == "month":
        today = dt.date.today()
        year, mon = map(int, args.month.split("-")) if args.month else (today.year, today.month)
        for category, currency, total, count in store.month_summary(year, mon):
            print(f"{category:<13} {currency} {total:>10.2f}  ({count})")


if __name__ == "__main__":
    main()
