"""Opt-in temporary-file setup for business fixtures, never production databases."""
from xautoposter.database import Database


def fixture_database(url, initialize=False):
    if not url.startswith('sqlite:///') or url == 'sqlite:///:memory:':
        raise ValueError('A temporary SQLite file fixture is required')
    db = Database(url, initialize=False)
    try:
        db.fixture_durability = (db.one('PRAGMA synchronous')['synchronous'],
                                 db.one('PRAGMA journal_mode')['journal_mode'])
        # Seeding synthetic starting state is not a crash/power-loss test.
        # Keep a real file, SQL constraints, transactions and the original lock.
        db.execute('PRAGMA synchronous=OFF')
        db.execute('PRAGMA journal_mode=MEMORY')
        if initialize:
            db.initialize()
        return db
    except BaseException:
        db.close()
        raise


def restore_fixture_durability(db):
    synchronous, journal = db.fixture_durability
    if db.conn.in_transaction or synchronous not in (0, 1, 2, 3) or journal not in (
            'delete', 'truncate', 'persist', 'memory', 'wal', 'off'):
        raise ValueError('Fixture setup must finish its real transactions before restoration')
    db.execute('PRAGMA journal_mode=' + journal)
    db.execute('PRAGMA synchronous=' + str(synchronous))
