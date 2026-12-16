"""Shared ``<alice-chat>`` web component.

Public surface:
    from web_components.alice_chat.mount import mount_alice_chat
"""

from .mount import DEFAULT_PREFIX, alice_chat_static_dir, mount_alice_chat

__all__ = ["DEFAULT_PREFIX", "alice_chat_static_dir", "mount_alice_chat"]
__version__ = "0.1.0"
