def spend(orders):
    import duckdb

    unique = {o["id"]: o for o in orders if o.get("simulated") is True}
    with duckdb.connect() as conn:
        conn.execute("CREATE TABLE demo_orders (supplier VARCHAR, currency VARCHAR, total_cents BIGINT)")
        if unique:
            conn.executemany("INSERT INTO demo_orders VALUES (?, ?, ?)",
                             [(x["supplier"], x["currency"], x["total_cents"]) for x in unique.values()])
        rows = conn.execute("SELECT supplier, currency, count(*), sum(total_cents) FROM demo_orders GROUP BY supplier,currency ORDER BY supplier,currency").fetchall()
    return [dict(zip(["supplier","currency","orders","total_cents"], row)) for row in rows]
