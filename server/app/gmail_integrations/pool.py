from psycopg.conninfo import conninfo_to_dict
from psycopg_pool import ConnectionPool


def open_pool(database_url: str) -> ConnectionPool:
    connection_info = conninfo_to_dict(database_url)
    supabase_transaction_pooler = (
        connection_info.get("host", "").endswith(".pooler.supabase.com")
        and connection_info.get("port") == "6543"
    )
    pool = ConnectionPool(
        conninfo=database_url,
        min_size=1,
        max_size=1 if supabase_transaction_pooler else 5,
        # Supabase's shared transaction pooler cannot reuse named prepared statements.
        kwargs={"prepare_threshold": None} if supabase_transaction_pooler else None,
        open=False,
    )
    try:
        pool.open(wait=True)
        with pool.connection() as connection:
            connection.execute("SELECT 1")
    except Exception:
        pool.close()
        raise
    return pool
