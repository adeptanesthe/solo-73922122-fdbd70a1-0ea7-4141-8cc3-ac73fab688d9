"""gunicorn / flask 运行入口：gunicorn 'wsgi:app'"""
from app.web import app  # noqa: F401

__all__ = ["app"]
