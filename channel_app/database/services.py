from sqlalchemy import create_engine as sa_create_engine
from sqlalchemy.pool import NullPool

from channel_app.core import settings

#: Tek paylaşılan engine. Önceden her `DatabaseService().create_engine()`
#: çağrısı (her LogService instance'ı, her API isteği) yeni bir engine + yeni
#: bir connection pool yaratıyordu; bu engine'ler dispose edilmediği için
#: bağlantılar birikip PgBouncer pool'unu tüketiyor ve `query_wait_timeout`
#: ("server closed the connection unexpectedly") hatasına yol açıyordu.
_ENGINE = None


class DatabaseService:
    def create_engine(self):
        global _ENGINE
        if _ENGINE is not None:
            return _ENGINE

        database_url = (
            f"postgresql+psycopg2://{settings.DB_USER}:{settings.DB_PASSWORD}"
            f"@{settings.DB_HOST}:{settings.DB_PORT}/{settings.DB_NAME}"
        )
        _ENGINE = sa_create_engine(
            database_url,
            echo=False,
            # PgBouncer zaten connection pooling yapıyor; SQLAlchemy'nin ayrıca
            # pool tutması idle-in-transaction bağlantı birikmesine ve fork
            # sorunlarına yol açıyor. NullPool: bağlantı iş bitince hemen kapanır.
            poolclass=NullPool,
            connect_args={
                "connect_timeout": 10,
            },
        )
        return _ENGINE
