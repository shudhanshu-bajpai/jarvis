from psycopg_pool import ConnectionPool


def open_pool(database_url: str) -> ConnectionPool:
    pool = ConnectionPool(conninfo=database_url, min_size=1, max_size=5, open=False)
    try:
        pool.open(wait=True)
        with pool.connection() as connection:
            connection.execute("SELECT 1")
    except Exception:
        pool.close()
        raise
    return pool
