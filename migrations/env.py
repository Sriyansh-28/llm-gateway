from alembic import context
from sqlalchemy import create_engine

from gateway.db import metadata
from gateway.settings import Settings

# The tests pass a URL in; everything else uses the app's own settings.
url = context.config.attributes.get("url") or Settings().sqlalchemy_url

with create_engine(url).connect() as connection:
    context.configure(connection=connection, target_metadata=metadata, compare_type=True)
    with context.begin_transaction():
        context.run_migrations()
