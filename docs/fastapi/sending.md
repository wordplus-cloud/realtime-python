# Sending from FastAPI

Your server sends events to rooms and to users, after its own work is saved. Everyone in the room gets them, sealed on the way, and a room that keeps history keeps them.

## To a room

```python
await realtime.to("order:1042").aemit("updated", {"status": "shipped"})
await realtime.to(["order:1042", "staff"]).aemit("updated", {"status": "shipped"})
```

- **`aemit()`** runs the request on a worker thread, so the event loop goes on. `emit()` is the same, blocking, for a sync route or a task.
- **The answer** is the kept event ids, by room, for the rooms that keep history.
- **A refusal** raises `RealtimeError`, whose `code` says why: `too_large`, `too_many`, `reserved` (one of the [reserved names](https://docs.wordplus.cloud/apps/errors/#reserved-names)), `bad_room` ([errors](https://docs.wordplus.cloud/apps/errors/)).
- **Up to 1 MB** an event, to up to 1,000 rooms at once.

## Not back to the tab that made it

A page that made the change already shows it. Send its tab with the request, and leave it out:

```js
// The page
await fetch( `/orders/${ id }/status`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'X-Realtime-Tab': rt.tab },
    body: JSON.stringify( { status: 'shipped' } ),
} );
```

```python
# The route
@app.post("/orders/{pk}/status")
async def order_status(pk: int, body: StatusBody, request: Request):
    order = await set_status(pk, body.status)
    await realtime.to(f"order:{pk}").except_tab(request.headers.get("x-realtime-tab")).aemit("updated", {"status": order.status})
    return {"ok": True}
```

## To a user

Every tab and device a user has open, wherever they are in your app:

```python
await realtime.to_user(42).aemit("notice", {"text": "Your order shipped"})
await realtime.to_user([42, 43]).to("staff").aemit("notice", {"text": "A new order"})
```

```js
rt.on( 'notice', ( data ) => toast( data.text ) );   // on the page, for its signed-in user
```

It is sealed with the key of the user, so only their pages read it. A user with nothing open gets nothing: send an email for what must reach them.

## Many at once

```python
from starlette.concurrency import run_in_threadpool

await run_in_threadpool(realtime.batch, [
    {"rooms": "order:1042", "event": "updated", "data": {"status": "shipped"}},
    {"users": 42, "event": "notice", "data": {"text": "Your order shipped"}},
])
```

They go in as few requests as WordPlus Cloud takes, 100 parts a request, so an action that tells several rooms and users costs one request. Each event gets the ids of what was kept, by room, and an event WordPlus Cloud would refuse, such as a name a room cannot have, raises before any is sent.

## Asking about a room

```python
shop = realtime.in_room("shop")
chat = realtime.in_room("chat:34:42")

await run_in_threadpool(shop.count)
await run_in_threadpool(shop.members)                  # of a presence room, their info opened
await run_in_threadpool(chat.history, limit=50)
await run_in_threadpool(chat.forget, event_id)         # one kept event, forget() for all
await run_in_threadpool(chat.kick, 43)                 # out now, and back only if your rule lets them in again
await run_in_threadpool(realtime.histories, {"chat:34:42": {"after": last_seen}, "chat:34:43": {"limit": 20}})   # many rooms in one request
```

They block, so an async route runs them with `run_in_threadpool`. `kick()` also moves a sealed room key on, so what is sent after it is not theirs to read, when your server keeps the key generations ([encryption](encryption.md#when-someone-loses-access)). `histories()` gives each room what its `history()` gives, by room, 100 rooms a request, for a job that reads its rooms every minute.

## A user

```python
await run_in_threadpool(realtime.user(42).disconnect)                 # out of everything at once
replies = await realtime.user(42).aask("cart", {"why": "checkout"})   # [{"data", "at"}]: their pages reply with rt.answer( "cart", fn )
await run_in_threadpool(realtime.user(42).refresh)                    # their entry and hidden state, told now
```

`disconnect()` takes the user out of every room, call and live stream on every connection, when you sign them out or block them. Their pages ask your routes again, so your rules decide whether they come back. It blocks, so an async route runs it with `run_in_threadpool`. `aask()` is `ask()` on a worker thread, as `aemit()` is `emit()`: it waits for the first reply, and gives `[]` when no page answers. `refresh()` tells WordPlus Cloud now what the next identity of the user would carry: their entry in your directory (`profile`) and whether they hide (`hidden`). Without it, an open page keeps the identity it loaded with until its token is renewed, up to 6 hours. Call it when a user renames, changes their picture, or turns "Hide my status" on or off: a user who hides is offline at once on every page. It is one request, sent to no page. The rooms in use, what your app uses, the log of your webhook, and group calls and live streams from your server: [sending in depth](https://docs.wordplus.cloud/apps/sending/#a-user), [calls](https://docs.wordplus.cloud/apps/calls/#from-your-server), [live streams](https://docs.wordplus.cloud/apps/streams/#from-your-server).

## Webhooks

Your server can hear what happens in rooms. Set the address on your app page in your WordPlus Cloud account (on your computer, through a tunnel: [while you develop](https://docs.wordplus.cloud/apps/sending/#while-you-develop)), `https://shop.example.com/api/realtime/webhook`, which `wr.router()` already answers. The rule of a room names the events of its pages that come here too (`webhook`), and `realtime.on()` gives each event, by its name, a handler of yours. Here:

1. **The chat of two**, such as `chat:34:42`, sends its messages here too.
2. **Each message** is kept once, by its `event_id`, from signed-in people alone.
3. **A user going offline** is marked away.

```python
# 1. The chat of two sends its messages here too. is_one_of is its rule, as in rooms.
realtime.room("chat:{a}:{b}", is_one_of, history=50, emit=["message", "typing"], webhook=["message"])

# 2. Each message, kept once by its event_id: a repeat has the same one.
def keep_message(e):
    # A guest in a public room sends with no "from": kept from signed-in people alone.
    if "from" not in e:
        return
    save_message(e["event_id"], e["room"], e["from"], e["data"]["text"], e["at"])

realtime.on("message", keep_message)

# 3. A user going offline.
realtime.on("user.offline", lambda e: mark_away(e["user"]))
```

- **What comes:** the page events a rule names in `webhook`, by their name. `room.occupied` and `room.vacated`, at once, or never with a room rule's `occupancy=False`, or with `occupancy=10` the vacated after the room stays empty 10 seconds (at most 60), neither said for a page that reloads. `member.joined` and `member.left`. `user.online` and `user.offline`. `stream.live` and `stream.ended`, a live stream going live and ending, with its name in `stream`. `call.ended`, `group.joined`, `group.left`, `stream.joined` and `stream.left`, what people used, with how long once it is over, to charge them by ([charging for calls and streams](https://docs.wordplus.cloud/use-cases/charging/)). `"*"` gets them all.
- **Checked and opened:** each request is signed, and checked before your handler sees it. Sealed data comes opened. The handlers run on a worker thread.
- **Taken once:** a copy of a delivery taken already is refused (`401`, `replayed_signature`), so whoever caught one cannot send its events to your handlers again. WordPlus Cloud signs each try anew, so a delivery tried again is taken. With several servers, keep the deliveries where they all see them ([several servers](deploying.md#several-servers)).
- **At least once:** each event has its id, so a repeat can be dropped. A request that fails is tried again for 24 hours.

## Use cases

Each with the rules of your server and the code of the page:

- [Live updates and notifications](https://docs.wordplus.cloud/use-cases/live-updates/): an order moving on, and a notice to one user in every tab
- [Every page and app of a user](https://docs.wordplus.cloud/use-cases/devices/): `ask()` and `rt.answer()`, and taking a user out of everything at once
- [Charging for calls and streams](https://docs.wordplus.cloud/use-cases/charging/): what each person used, from the webhook
- [Members-only streams](https://docs.wordplus.cloud/use-cases/members-only/): telling the members by `to_user()` when a stream goes live

More, with Node and PHP side by side: [sending in depth](https://docs.wordplus.cloud/apps/sending/).
