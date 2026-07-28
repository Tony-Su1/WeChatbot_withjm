# -*- coding: utf-8 -*-

"""Offline update placeholder.

The project update feature is intentionally disabled during local development
to avoid any external network access. Reintroduce update logic only when the
release/update workflow is ready.
"""


def check_and_update():
    message = "[OFFLINE] Project update check is disabled."
    print(message)
    return {
        "success": True,
        "message": message,
        "updated": False,
    }


if __name__ == "__main__":
    check_and_update()
