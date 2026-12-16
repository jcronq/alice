"""Shared ``<alice-tabs>`` web component.

Public surface:
    from web_components.alice_tabs.mount import mount_alice_tabs
"""

from .mount import DEFAULT_PREFIX, alice_tabs_static_dir, mount_alice_tabs

__all__ = ["DEFAULT_PREFIX", "alice_tabs_static_dir", "mount_alice_tabs"]
__version__ = "0.1.0"
