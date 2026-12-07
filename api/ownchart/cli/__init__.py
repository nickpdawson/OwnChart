"""``ownchart`` operator CLI: doctor, backup, restore, upgrade.

Standard library only, so it runs from a checkout with any Python 3.12
(``python -m ownchart.cli``) without installing the API's dependencies.
"""

from ownchart.cli.app import main

__all__ = ["main"]
