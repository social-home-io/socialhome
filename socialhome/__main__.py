"""Entry point: ``python -m socialhome``."""

from wirehawk import web

from .app import create_app
from .config import Config

if __name__ == "__main__":
    app = create_app(Config.from_env())
    web.run_app(app, config=app.config)
