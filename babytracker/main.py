'ASGI entrypoint: uvicorn babytracker.main:app'

import logging

from babytracker.api import create_app

# Uvicorn configures its own loggers but not the root; this gives the app's INFO logs
# (weather fetches, place searches) and warning/error logs one visible stderr stream.
logging.basicConfig(level=logging.INFO, format='%(levelname)s: %(name)s: %(message)s')

app = create_app()
