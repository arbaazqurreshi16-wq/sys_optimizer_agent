"""System optimizer agent package.

Scheduled-path code in this package uses only the Python standard library
and ``psutil`` (see AGENTS.md). Keep this module import-light so importing
``src.cleaner`` never forces ``psutil``/metrics imports.
"""
