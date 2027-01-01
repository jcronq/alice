"""The line to another household's Alice: messages both ways, and nothing else.

``identity``  who we are on the line, and the invitation code
``store``     the partners and the switch, in a file only Alice's container has
``lines``     the listener, the dialling, and what is said on the line
``rules``     what a partner's message may make her do

The daemon meets it as :class:`alice_speaking.transports.link.LinkTransport`, the owner as Config, Another Alice in
the app. Why it is built this way: ``docs/components/links.md``.
"""
