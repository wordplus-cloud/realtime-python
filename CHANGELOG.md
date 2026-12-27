# Changelog

## 1.2.1 - 2026-12-27

Every name that worked in 1.2.0 still works.

### Look at your live streams

- **Set `quality` if your hosts shouldn't choose a larger picture.** Since 1.2.0 the studio lets a host choose up to
  Ultra HD, and those release notes didn't say what it costs. A viewer of a picture above Full HD with Standard detail
  counts for more than one, up to five, toward the viewers your plan includes and in credits. Give `stream_token()`
  or your rule a `quality` of `720p`, `1080p` or `1440p` to set the most a host may choose. A host who chooses nothing
  streams as before, in Full HD with Standard detail, where a viewer counts for one.

  | The host streams in | A viewer counts |
  |---|---|
  | HD, Standard detail | 0.5 |
  | HD, High detail, or Full HD, Standard detail | 1 |
  | Full HD, High detail, or 1440p, Standard detail | 1.67 |
  | 1440p, High detail | 2.5 |
  | Ultra HD, Standard detail | 3.33 |
  | Ultra HD, High detail | 5 |

### Fixed

- **Adding a person to a call** turned off the camera and the microphone of both people in it, as the call went on as a
  group call. They stay as they were.
- The docs said that a host sends up to 1080p at most.

## 1.2.0 - 2026-12-27

Every name that worked in 1.1.0 still works.

### Security

- **The webhook takes a delivery once.** A signed delivery was taken again, whole, for as long as its time was within
  the 5 minutes either side, so anyone who caught one could send its events to your handlers again. Each is now kept by
  its signature for 10 minutes, and a copy is answered `401` (`replayed_signature`). WordPlus Cloud signs each try anew,
  so a delivery tried again is taken. The deliveries are kept in files that every worker of a server shares
  (`FileDeliveries`, the default), or where `webhook_deliveries` says: a `DeliveryStore` your servers share, such as
  Redis or Django's cache, where several of them take the webhook. A store that fails answers `500` (`store_failed`),
  and the delivery is sent again later.

### New

- **Occupancy.** A room's `occupancy` says when your server hears `room.occupied` and `room.vacated`: at once (`True`,
  the default), never (`False`), or after the room stays empty a number of seconds, up to 60, neither said for a page
  that comes back within them, as a reload or the next page of your app does. A realtime server without it reads the
  token as before.
- **A batch in as few requests as WordPlus Cloud takes.** `batch()` sends its events 100 parts a request, not one
  request an event, each event still given its own ids, and an event WordPlus Cloud would refuse raises before any is
  sent.
- **`histories()`.** The history of many rooms in one request, 100 rooms a request, each as `room( name ).history()`
  gives it, for a job that reads its rooms every minute. A realtime server from before it is asked room by room.
- **`user( id ).refresh()`.** Tells WordPlus Cloud now what the next identity of a user would carry, their entry in your
  directory and whether they hide, so their open pages follow at once rather than when their token is renewed, up to 6
  hours later. Call it when a user renames, changes their picture, or turns "Hide my status" on or off. A realtime
  server from before it answers `http_404`.
- **Browser files.** The browser files are those of `@wordplus/realtime` 1.3.0: calls that hold on a weak or changing
  connection, with the picture and the microphone back by themselves once it is clear.

## 1.1.0 - 2026-11-18

Every name that worked in 1.0.2 still works.

### New

- **Group calls moderated as in Better Messages.** The calls route takes a host's Ban (for the minutes given, or until
  the call ends), Mute and Allow Microphone held until the call ends, the rules (Mute Everyone, Lock, Broadcast Mode),
  Ask to turn on a camera or microphone and End for Everyone, and everyone's raised hand (`{"hand": …}`). Make Listener
  and its promotion from the call screen now hold until the call ends, while a mute stays once. Every group call token
  carries `acts` and a `member` proof, and the room answer `acts`, so the screen offers only what both this package and
  WordPlus Cloud take. On a call: `ban()`, `unban()`, `bans()`, `unmute()`, `rules()`, `hand()`, `lower_hands()` and
  `ask()`, `mute(…, hold=True)` and `permit(…, hold=True)` (no hold by default, as before), each taking `by`. The
  `call.moderated` webhook tells your server of each act.
- **You decide who may call.** `call_token()`, `group_call_token()` and `stream_token()` make the token for a route of
  your own that decides who may call, join or watch. Also `to_everyone()`, `room( name ).remove_everyone()`,
  `.recheck( user )` and `.recheck_everyone()`.
- **Spotlight.** A host puts people in the spotlight for everyone through the calls route (up to four; a fifth is refused
  as `spotlight_full`), and takes everyone out by naming nobody. Also on a call: `let_speak()`, `make_listener()`,
  `spotlight_on()`, `spotlight_off()` and `mute( user )`.
- **Rooms of two people.** `calls( "support:{pair}" )` and `room( "chat:{pair}" )` let in the two people the name holds and
  nobody else, with no rule to write. `room( "chat:7" )` with only a name is that one room, with `emit()` and `remove()`.
- **The same words as the other packages.** `app` is the name of the app's key (`site` still works), `Realtime( app=... )`
  and `Realtime.from_environment( app=... )`. `history` takes `{ "last": 50, "seconds": 120 }` (`days` still works).
  `user( id ).emit()` as a room has it, `except_tab` among any emit's options, and a stream's `remove()`.
- **Async code.** `realtime.aio` is everything awaited, each request on a worker thread, so a FastAPI route never holds the
  event loop. `aask()` asks a user's pages from async code.
- **A command.** `wordplus-realtime init` writes the keys into `.env` (and adds it to `.gitignore`) with a local key made
  for the app, changing nothing already there, and `check [address]` says whether the keys and routes work and what to fix,
  including behind Django's CSRF check.
- **Browser files.** The browser files are the newest of `@wordplus/realtime`, with the call screens, effects and streams of its 1.2.0:
  the group call screen offers the moderation above, and `noiseDefault: 'auto'` in the page's call screen settings turns
  AI Noise Removal on for people who never chose (`'off'` stays the default).
- A name no rule owns is said once in the log, with what to declare.

### Changed

- Call and stream tokens say when they were signed to the millisecond (`ms`, beside `iat`), as room tokens do, so someone removed from a call and let back in within the same second gets in once the cloud reads it.
- The directory hash follows the day, so an app whose users keep reconnecting no longer keeps an entry sealed weeks ago.
- A room's `history` takes any number, rounded down: `20.0`, which a settings file may hand over, no longer keeps no history.

### Fixed

- A name or id with a newline at its end was accepted (`order:42\n` reached the rule as `42`); it is now refused, as the
  other servers refuse it.
- `ask()` held the event loop of an async app while waiting for a page; use `aask()`.
