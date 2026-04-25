"""Print warehouse coverage: rows + ts ranges per (table, coin)."""
from datetime import datetime, timezone

from warehouse import db, reader


def fmt(ts):
    if ts is None:
        return "-"
    return datetime.fromtimestamp(int(ts) / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")


def main():
    with db.connect() as conn:
        df = reader.coverage_summary(conn)
    if df.empty:
        print("(empty warehouse)")
        return
    df["min_ts"] = df["min_ts"].map(fmt)
    df["max_ts"] = df["max_ts"].map(fmt)
    print(df.to_string(index=False))


if __name__ == "__main__":
    main()
