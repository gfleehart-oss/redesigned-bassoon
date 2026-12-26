"""Web app for LTL quoting. Uses the palletquote package; the package never imports it."""


def create_app(*args, **kwargs):
    from web.app import create_app as factory

    return factory(*args, **kwargs)


__all__ = ["create_app"]
