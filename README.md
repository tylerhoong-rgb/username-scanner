# Username scanner

Finds usernames that look available on Roblox, Minecraft and Discord, and tells you so you can claim them yourself.

**Website:** https://tylerhoong-rgb.github.io/username-scanner/

**Command line** (Python 3, nothing to install): `python3 username_scanner.py`

## Discord and NameMC

Discord blocks lookups for up to half an hour at a time, and its limit isn't published and varies. To make blocks less likely, the scanner sends it at most 12 names every 35 minutes, and by default only names already free on Roblox or Minecraft. If it is blocked anyway, it waits and carries on.

NameMC blocks automated access, so the scanner never contacts it. Copy names from its site and paste them into "Names copied from NameMC".

## How the website checks names

Everything runs in your browser. Names being checked are sent to:

- Discord, directly
- [PlayerDB](https://playerdb.co), a third-party service, for Minecraft
- [RoProxy](https://roproxy.com), a third-party proxy, for Roblox

Roblox and Mojang don't allow lookups from other websites, which is why those two go through a third party. The command line version contacts Roblox and Mojang directly.

"Available" means no account has the name right now. A platform can still refuse it. Instagram has no reliable public lookup, so each hit links to its Instagram page to check by hand.

`words.txt` comes from the public domain 1934 Webster's word list, with words that platforms are likely to ban removed (slurs, profanity, sexual terms, drugs, violence). The filter isn't exhaustive, and each platform has the final say. Names from the other scan modes aren't filtered.
