import os
from sqlalchemy import URL, create_engine
from redis import Redis

DRIVER = os.getenv('DB_DRIVER', 'postgresql+psycopg')
IS_MYSQL = DRIVER.startswith('mysql')


def _build(default_user, default_host, default_name):
    return URL.create(DRIVER, username=os.getenv('DB_USER', default_user),
                      password=os.getenv('DB_PASSWORD', 'local-db-demo'),
                      host=default_host, database=default_name,
                      query={'charset': 'utf8mb4'} if IS_MYSQL else {})


engine = create_engine(_build('app', os.getenv('DB_HOST', 'db'), os.getenv('DB_NAME', 'workflow')),
                       pool_pre_ping=True)
# Optional read-only replica used to answer receipt lookups. When unset, the
# lookup answers honestly that no replica is configured rather than guessing.
REPLICA_HOST = os.getenv('DB_REPLICA_HOST', '').strip()
replica_engine = create_engine(
    URL.create(DRIVER, username=os.getenv('DB_REPLICA_USER', 'app_ro'),
               password=os.getenv('DB_REPLICA_PASSWORD', os.getenv('DB_PASSWORD', 'local-db-demo')),
               host=REPLICA_HOST, database=os.getenv('DB_REPLICA_NAME', os.getenv('DB_NAME', 'workflow')),
               query={'charset': 'utf8mb4'} if IS_MYSQL else {}),
    pool_pre_ping=True) if REPLICA_HOST else None
# Capped replica lag we are willing to call "definitely not signed yet".
REPLICA_MAX_LAG_SECONDS = int(os.getenv('DB_REPLICA_MAX_LAG_SECONDS', '300'))
cache = Redis.from_url(os.getenv('REDIS_URL', 'redis://redis:6379/0'), socket_timeout=3)
AUTH_KEY = os.environ['AUTH_KEY']
# Receipts are HMAC-signed independently of the primary database so a stale
# replica, an outage, or a failed switchover can still authenticate them.
# Accept a comma-separated list to allow key rotation without invalidating old
# receipts.
RECEIPT_KEY = tuple(key.strip() for key in os.getenv('RECEIPT_KEY', AUTH_KEY).split(',') if key.strip())
# Stable name of this signing deployment. Retained on every receipt so a
# receipt minted before a switchover still identifies the original signer.
SIGNING_ORIGIN = os.getenv('SIGNING_ORIGIN', 'primary').strip() or 'primary'
ARTIFACTS = os.getenv('ARTIFACTS_DIR', '/work')
