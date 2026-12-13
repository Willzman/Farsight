# Phase 7: headless client, `mod-farsight-remote`, remote features

Status (2026-12-13):
- **7a** in progress: log in, characters, enter world, chat, mail and logout are done and tested on DEV;
  movement, interaction and casting are next.
- **7b** done: `mod-farsight-remote` is fork PR #626, running on DEV.
- **7c** done on DEV: remote Auction House (search, bid, buyout, sell), auction mail collection, live
  AH notifications, guild chat and calendar RSVP, for the DEV test accounts (admin/agent) and through
  the player path (website sign-in, Remote page). Stable needs the owner to merge #626 into `Stable` and
  turn the module on there (see "Turning it on for Stable").

API and CLI: `docs/API.md`.

## 7a. Headless client (`client/`, package `farsight_client`)

Pure Python (asyncio, no dependencies). Packet layouts are taken from the SkyFire fork's own handlers.
Opcode numbers are generated from the fork's `Opcodes.cpp` by `client/tools/gen_opcodes.py`
(486 client and 569 server opcodes).

| Part | File | Source in the fork |
|---|---|---|
| SRP6 login, realm list | `auth.py`, `srp.py` | `authserver/Server/AuthSocket.cpp`, `shared/Cryptography/Authentication/SRP6.cpp` |
| Connection greeting, auth challenge/session, ARC4-drop1024 header crypt, 4-byte headers | `world.py` | `game/Server/WorldSocket.cpp`, `shared/Cryptography/Authentication/AuthCrypt.cpp` |
| Bit-packed fields and GUIDs (MSB-first bits, byte XOR 1) | `bits.py` | `shared/Packets/ByteBuffer.h` |
| Character list / create / login, verify world | `world.py` | `Handlers/CharacterHandler.cpp`, `Player::BuildEnumData` |
| Time sync and ping (keepalive) | `world.py` | `MiscHandler.cpp`, `WorldSocket::HandlePing` |
| Chat out (say, yell, guild, officer, party, whisper) and in (`SMSG_MESSAGECHAT`) | `world.py` | `ChatHandler.cpp`, `ChatHandler::BuildChatPacket` |
| Logout | `world.py` | `MiscHandler.cpp` |

Incoming packets are checked:
- the sizes fit the layout, and the character list has no bytes left over;
- opcodes not in the table are counted (`unknown_opcodes`);
- a parse error becomes an event and does not end the session.

The client never writes to a database: everything goes through the game protocol, so the server
applies its normal rules (names, limits, race/class combinations).

**Backend sessions** (`backend/farsight/headless.py`, admin only):
- The DEV realm only (`[devtools] realm`); every other realm is refused before anything else happens.
- Sessions log in only as Farsight's service account (the `[commands] ra_credentials_file` account,
  `FARSIGHT`). No passwords are accepted through the API.
- At most 3 sessions. A second session for the same account is refused, because a second login would
  kick the first.
- Sessions close after 30 minutes idle or 4 hours in total, and on backend shutdown (with a logout first).
- Audit actions: `client_open`, `client_create`, `client_enter`, `client_chat`, `client_logout`, `client_close`.

**Tested on DEV (2026-12-13):**
- login, realm list, world auth, character list (empty, then one);
- created `Farsighteye` (human warrior, guid 57, account FARSIGHT) through `CMSG_CHAR_CREATE`;
- entered the world in Elwynn: 383 server packets in 9 s, none unknown;
- `say` came back as `SMSG_MESSAGECHAT` with the sender's name; the MOTD came through as system messages;
- logged out (`SMSG_LOGOUT_COMPLETE`);
- the same flow through the CLI; STABLE refused (409); the second session refused (409).

**Manual test without the backend:** `python -m farsight_client --creds FILE --realm 2 --char NAME --say TEXT`.
FILE has `user=` and `password=` lines.

**Still to do in 7a:**
- Movement (heartbeat/start/stop with the 5.4.8 bit-packed movement blocks).
- Object updates (`SMSG_UPDATE_OBJECT`): which units are around and their state.
- Interacting with NPCs and gossip, and casting (`CMSG_CAST_SPELL`).
- These let the test runner (Phase 8) and the Phase 5 leftovers (cooldown, lockout and respawn resets)
  use the client.

## 7b. `mod-farsight-remote` (fork module): done, PR #626

The owner approved this design and the core hooks on 2026-12-13. As built:
- The flag goes in the 20 bytes of `CMSG_AUTH_SESSION` that the core reads and skips (two u32 at the
  start, then a u64 and a u32 in the middle), not in the addon data. The addon data would be saved to the
  `addons` table.
- The module reads the packet through the existing `ServerScript::OnPacketReceive` hook, so the flag
  itself needs no core change.
- The HMAC covers the auth digest and the account name. The digest is unique per connection, so a
  captured value is useless on another connection.
- Hooks: `ServerScript::OnRemoteAuctioneer(session, spawnId)` (the module names the auctioneer spawn of
  the character's faction: Fitch 31018 / Drezmit 162041) and `OnRemoteMailbox(session)`.
- Core changes:
  - `WorldSession::GetAuctioneerFaction` replaces the 8 auctioneer checks;
  - `HasRemoteMailAccess` lets remote sessions list mail and mark read / take only from auction mail.

The original proposal follows.

What it must do: let a flagged remote session use the Auction House, and collect its AH mail, without
standing at an auctioneer or a mailbox. The character is never moved.

**Session flag (cannot be faked by a normal client):**
- The headless client puts an entry named `FarsightRemote` in the addon data of `CMSG_AUTH_SESSION`.
  Its value is HMAC-SHA1(secret, server seed ‖ account name).
- The secret is in `<prefix>/etc/farsight_remote.conf`, together with `Enabled` and
  `AllowedAddress = 127.0.0.1`.
- The module accepts the flag only if:
  - the socket's peer address is the allowed address;
  - the HMAC matches;
  - the account is not a GM and not a bot account.
- A normal game client cannot produce the HMAC without the secret. Even a local process needs the
  secret file, which is readable only by `william`.

**Core change needed (small, but in core files):**
- Every AH handler gets the auctioneer creature with `GetNPCIfCanInteractWith(guid, UNIT_NPC_FLAG_AUCTIONEER)`.
  There are 8 places in `AuctionHouseHandler.cpp`. The creature's faction then picks the auction house.
- Mail checks the mailbox with `CanOpenMailBox` (`MailHandler.cpp:304`).
- A remote session has no auctioneer nearby. So each of those places needs one hook, for example
  `sScriptMgr->OnAuctioneerCheck(session, guid, creature)` / `OnMailboxCheck(...)`.
  - The hook returns true for flagged sessions only, and the module then uses the auction house of the
    character's faction (`AuctionMgr::GetAuctionsMapByHouseId`).
  - The mail hook is for AH mail only: items and gold from the AH. It is never used for sending mail.
- This is the only core edit.
- Alternative: the module spawns a private, invisible auctioneer next to the character. It was turned
  down: it creates world objects and is fragile.

## 7c. Remote features (STABLE, real players only)

Order: AH buying, notifications, guild chat, calendar RSVP, then AH selling/collecting.

**Rules (enforced in the backend):**
- STABLE: only real player accounts acting on their own account, and only when the player starts the
  action on the website. Never GM, bot or service accounts.
- DEV: admins and the agent, only with dedicated test player accounts listed in the config. Admin
  requests targeting STABLE are refused.
- A warning before logging in: it kicks the account if it is in game.
- The password is asked for each remote session and held in memory only for that session; it is
  never stored.
- Spending gold needs an explicit confirmation. Plus rate limits and an audit log.
- No direct database writes.

## Test accounts (DEV)

`FSTEST1` and `FSTEST2` are normal player accounts (gmlevel 0), created on 2026-12-13 with
`deploy/create_ra_account.py --player`. Their passwords are in `~/farsight-secrets/test-*.cnf` (600) and
were never shown. Characters:
- Fstestone: Alliance human warrior (FSTEST1);
- Fstestthree: Horde orc hunter (FSTEST1);
- Fstesttwo: Horde orc warrior (FSTEST2).

Test gold and items come from GM `send money` / `send items` on DEV. They are collected at the Razor Hill
mailbox (spawn 48359; `tele name <char> RazorHill` while offline). This is a DEV setup step, not a
remote feature.

## 7c results (DEV, 2026-12-13)

- Remote session (FSTEST2/Fstesttwo in Razor Hill): AH search answered from the Horde house.
- Fstestthree posted 5 Linen Cloth remotely (bid 10c, buyout 1s, confirm step). The auction was stored
  with auctioneer 162041.
- Fstesttwo bought it out remotely (confirm step; a wrong token was refused): 100c taken. The won cloth
  came as auction mail and was taken with no mailbox; the item's owner changed to Fstesttwo.
- Taking a normal mail's item remotely gets no answer from the server (refused). At the mailbox it works.
- At the server: no secret, a wrong secret, and the GM account FARSIGHT with the right secret all get no
  AH. Only a test player account with the right secret does.
- Fixed while testing: the auction entry has 8 enchantment slots (`PROP_ENCHANTMENT_SLOT_0`), not 10.

Later the same day (player path, notifications, guild chat, calendar):
- Signed in to the website as FSTEST2 (player role, sees only Stable in the Armory):
  - `GET /api/dev/remote` said enabled; `GET /api/stable/remote` said not enabled (module not on Stable).
  - Logging in with another account's character was refused (404).
  - Login entered the world as Fstesttwo. AH search, bags, mail, calendar and notifications all
    answered. An RSVP for an invite that isn't the character's was refused (404).
- FSTEST1 signed in could not reach FSTEST2's session (404). Neither could the admin token, through
  the admin or the player routes (404). The admin list shows it.
- Guild chat: DEV guild "Farsight Testers" (Fstesttwo leader, Fstestthree member, made with GM
  `guild create`/`guild invite`). The website session and Fstestthree in game each received the other's
  messages.
- Calendar: Fstestthree made an event inviting Fstesttwo. Fstesttwo accepted from the website;
  `calendar_invites.status` became 1.
- Live notifications: Fstesttwo sold Linen Cloth and Fstestthree bought it out, both online. The seller
  got `ah_sold` and `new_mail`, the buyer `ah_won` and `new_mail`. The buyer took the item from auction
  mail remotely.
- Bug found: the core's `HandleCalendarAddEvent` reads a 3.3.5-style invite list that the 5.4.8 client
  doesn't send (fork issue #627, B86). The test event was sent in the layout the server reads.

## Player path (as built)

- The Armory's **Remote** page (`#/remote`) shows:
  - your auction house mail as notifications (no game login needed);
  - a login form: character, game password, and a "log me out of the game if I'm playing" box, with the
    kick warning.
- Once logged in:
  - Auction House search with Bid / Buy (a confirm dialog shows the price);
  - Sell from your bags (bid, buyout, duration; confirm);
  - Mail, with Take on auction mail;
  - guild chat (sends, and shows incoming guild messages and AH events every 5 s);
  - calendar invites with Accept / Tentative / Decline;
  - Log out.
- The password goes to the backend in one request, is used for the auth login and dropped.
- Sessions:
  - one per account, at most 10 player sessions in all, kept apart from the 3 admin sessions;
  - closed after 15 minutes unused (polling the page doesn't count) and after 4 hours.
- Players reach only their own session. Admins (token or GM accounts) cannot act on a player's session,
  only list and close it. Every action is audited as `player:<account id>`.
- Realms: Stable for everyone. DEV only for the accounts in `[remote] dev_test_accounts`, so the
  whole path can be tested on DEV first.

## Turning it on for Stable (owner)

1. Merge #623 and #626 into `Development`, then `Development` into `Stable`, and build the Stable realm.
2. On the server, generate a Stable secret into `~/farsight-secrets/remote-stable.secret` (600). Put it
   in `~/skyfire/stable/etc/farsight_remote.conf` with `FarsightRemote.Enable = 1`, and restart
   `skyfire-world-stable`.
3. Add `stable = "/home/william/farsight-secrets/remote-stable.secret"` to `[remote] secret_files` in
   `~/farsight/config.toml` and restart `farsight-backend`. The Remote page then works for players on
   Stable.
