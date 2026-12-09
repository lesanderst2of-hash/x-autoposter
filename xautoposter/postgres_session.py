"""Shared PostgreSQL session connection with bounded queries and required TLS."""

from urllib.parse import parse_qs, urlsplit


def connect_session(url):
    try:
        parsed = urlsplit(url)
        if (parsed.scheme not in {"postgres", "postgresql"} or not parsed.hostname
                or parsed.port == 6543 or parse_qs(parsed.query).get("sslmode") not in
                (["require"], ["verify-ca"], ["verify-full"])):
            raise ValueError
    except (ValueError, TypeError):
        raise ValueError("session_connection_with_tls_required") from None
    import psycopg

    conn = psycopg.connect(url, autocommit=True, connect_timeout=10)
    try:
        # Callers explicitly select their own application schema after connecting.
        conn.execute("SET search_path TO pg_catalog")
        conn.execute("SET statement_timeout='10s'")
        conn.execute("SET lock_timeout='2s'")
        return conn
    except BaseException:
        conn.close()
        raise
